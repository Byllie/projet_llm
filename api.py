"""API FastAPI : profils chercheurs, recommandations, newsletter, liens trackés et chatbot.

Lancement : uvicorn api:app --host 0.0.0.0 --port 8000
"""

import os
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import psycopg2
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field, StringConstraints

from bd import (
    create_clicks_table,
    create_google_tokens_table,
    create_profiles_table,
    create_schema,
    create_sent_articles_table,
    db_connect,
    find_top_articles,
    get_article,
    get_google_token,
    get_profile,
    get_recent_clicked,
    insert_articles,
    log_click,
    record_recommended,
    update_profile_embedding,
    upsert_profile,
)
from chatbot import ChatError, chat
from google_oauth import GoogleNotConnected, auth_url, exchange_code
from embed_articles import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL,
    embed_articles,
    embed_texts,
    extract_search_terms,
    generate_interests,
)
from fetch_articles import extract_orcid, fetch_author, fetch_author_works, search_articles
from newsletter_gen import build_newsletter_html, generate_content, short_id
from tracker import make_token, read_token

EMBEDDING_WEIGHT = 0.1  # part de l'article cliqué dans le profil mis à jour
BASE_URL = os.environ.get("APP_BASE_URL", "http://localhost:8000")


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
ArticleId = Annotated[int, Field(strict=True, gt=0)]


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: Text


class ChatRequest(BaseModel):
    message: Text
    username: str | None = Field(default=None, min_length=1, max_length=64)
    history: list[Message] = Field(default_factory=list, max_length=12)
    article_ids: list[ArticleId] = Field(default_factory=list, max_length=5)


class Source(BaseModel):
    id: int
    title: str
    doi: str | None
    authors: list[str]
    tracked_url: str | None = None
    reject_url: str | None = None


class ChatResponse(BaseModel):
    answer: str
    sources: list[Source]
    article_ids: list[int]


@asynccontextmanager
async def lifespan(app):
    conn = db_connect()
    try:
        create_schema(conn, dim=EMBEDDING_DIM)
        create_profiles_table(conn, dim=EMBEDDING_DIM)
        create_clicks_table(conn)
        create_sent_articles_table(conn)
        create_google_tokens_table(conn)
    finally:
        conn.close()
    yield


app = FastAPI(title="Scholar Digest", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in os.environ.get(
        "FRONTEND_ORIGINS", "http://localhost:5173,http://localhost:3000"
    ).split(",") if origin.strip()],
    allow_methods=["POST", "GET"], allow_headers=["Content-Type"],
)


class ProfileIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    interests: str | None = Field(default=None, max_length=8000)
    orcid: str | None = Field(default=None, max_length=64)


def article_url(art):
    return art["doi"] or art["openalex_id"]


@app.post("/profiles")
def create_profile(body: ProfileIn):
    """Crée ou met à jour un profil et retourne son top 10.

    Fournir soit `interests` (texte libre), soit `orcid` (lien ou identifiant) :
    dans ce cas le LLM rédige les intérêts à partir du profil OpenAlex
    du chercheur et de ses travaux.
    """
    if not body.interests and not body.orcid:
        raise HTTPException(422, "Fournir interests ou orcid")

    orcid_nom = None
    if body.interests is None:
        orcid = extract_orcid(body.orcid)
        if not orcid:
            raise HTTPException(422, "ORCID invalide (attendu : 0000-0000-0000-0000 ou lien orcid.org)")
        author = fetch_author(orcid)
        if not author:
            raise HTTPException(404, f"Aucun chercheur OpenAlex trouvé pour l'ORCID {orcid}")
        author_id = author["id"].rsplit("/", 1)[-1]
        works = fetch_author_works(author_id, limit=12)
        body.interests = generate_interests(author, works)
        orcid_nom = author.get("display_name")

    conn = db_connect()
    try:
        existing = get_profile(conn, body.username)
        if existing != (body.interests, EMBEDDING_MODEL):
            embedding = embed_texts([body.interests])[0]
            upsert_profile(conn, body.username, body.interests, embedding, EMBEDDING_MODEL)
        recos = find_top_articles(conn, body.username, 10)
        return {
            "username": body.username,
            "orcid": orcid_nom,
            "interests": body.interests,
            "recommandations": recos,
        }
    finally:
        conn.close()


@app.get("/profiles/{username}")
def read_profile(username: str):
    """Retrouve un profil sans recalculer ou modifier son embedding."""
    conn = db_connect()
    try:
        profile = get_profile(conn, username)
        if not profile:
            raise HTTPException(404, "Profil inconnu")
        return {"username": username, "interests": profile[0], "embedding_model": profile[1]}
    finally:
        conn.close()


@app.post("/profiles/{username}/collect")
def collect_for_profile(username: str, limit: int = 20, days: int = 365):
    """Collecte des articles correspondant aux intérêts du profil.

    La requête mélange l'intérêt déclaré et les clics récents : elle s'adapte
    à terme à la dérive du chercheur, sans jamais l'interdire.
    """
    if limit < 1 or limit > 50:
        raise HTTPException(422, "limit doit être compris entre 1 et 50")
    conn = db_connect()
    try:
        profile = get_profile(conn, username)
        if not profile:
            raise HTTPException(404, "Profil inconnu")

        clicked = get_recent_clicked(conn, username, limit=10)
        query = extract_search_terms(profile[0], clicked_titles=clicked)
        articles = search_articles(query, days=days, limit=limit)
        if not articles:
            return {"username": username, "requete": query, "ajoutes": 0}

        embeddings = embed_articles(articles)
        insert_articles(conn, articles, embeddings)
        return {
            "username": username,
            "requete": query,
            "ajoutes": len(articles),
            "articles": [{"name": a["name"], "journal": a["journal"]} for a in articles],
        }
    finally:
        conn.close()


@app.get("/profiles/{username}/recommendations")
def recommendations(username: str, limit: int = 10):
    if limit < 1 or limit > 100:
        raise HTTPException(422, "limit doit être compris entre 1 et 100")
    conn = db_connect()
    try:
        if not get_profile(conn, username):
            raise HTTPException(404, "Profil inconnu")
        results = []
        for art in find_top_articles(conn, username, limit):
            art = dict(art)
            art["tracked_url"] = f"{BASE_URL}/r/{make_token(username, art['id'])}"
            art["reject_url"] = f"{BASE_URL}/r/{make_token(username, art['id'])}?a=less"
            results.append(art)
        return results
    finally:
        conn.close()


@app.post("/profiles/{username}/newsletter")
def generate_newsletter(username: str, limit: int = 10):
    """Génère la newsletter : intro + accroches rédigées par LLM, liens trackés."""
    conn = db_connect()
    try:
        profile = get_profile(conn, username)
        if not profile:
            raise HTTPException(404, "Profil inconnu")
        articles = find_top_articles(conn, username, limit)
        if not articles:
            raise HTTPException(409, "Aucun article en base : lance d'abord la collecte")

        content = generate_content(profile[0], articles)
        tracked_urls = {
            a["openalex_id"]: {
                "url": f"{BASE_URL}/r/{make_token(username, a['id'])}",
                "reject_url": f"{BASE_URL}/r/{make_token(username, a['id'])}?a=less",
            }
            for a in articles
        }
        html = build_newsletter_html(username, profile[0], articles, content, tracked_urls)
        # La génération vaut envoi : ces articles ne seront plus recommandés.
        record_recommended(conn, username, [a["id"] for a in articles])
        return {
            "username": username,
            "intro": content["intro"],
            "articles": [
                {
                    "name": a["name"],
                    "abstract": a["abstract"],
                    "accroche": content["accroches"].get(short_id(a["openalex_id"]), ""),
                    "tracked_url": tracked_urls[a["openalex_id"]]["url"],
                    "reject_url": tracked_urls[a["openalex_id"]]["reject_url"],
                    "similarity": a["similarity"],
                }
                for a in articles
            ],
            "html": html,
        }
    finally:
        conn.close()


@app.get("/r/{token}")
def clicked(token: str, a: str = "open"):
    """Lien tracké : enregistre l'action, ajuste l'embedding, redirige.

    a=open (défaut) : lecture — l'embedding du profil glisse de 10 % vers
    l'article, puis redirection vers l'article.
    a=less : « cet article ne m'intéresse pas » — poids négatif équivalent
    qui annule l'effet d'un clic, puis page de confirmation.
    """
    try:
        payload = read_token(token)
    except Exception:
        raise HTTPException(400, "Lien invalide ou expiré")
    username, article_id = payload["u"], payload["a"]
    action = "less" if a == "less" else "open"

    conn = db_connect()
    try:
        art = get_article(conn, article_id)
        if not art:
            raise HTTPException(404, "Article inconnu")
        log_click(conn, username, article_id, action=action)
        weight = EMBEDDING_WEIGHT if action == "open" else -EMBEDDING_WEIGHT
        update_profile_embedding(conn, username, article_id, weight=weight)
    finally:
        conn.close()

    if action == "less":
        return HTMLResponse(
            content=(
                "<html><body style=\"font-family:sans-serif;text-align:center;padding:3em\">"
                "<h2>C'est noté.</h2>"
                "<p>Cet article ne vous sera plus proposé, et votre profil a été"
                " recentré sur vos autres intérêts.</p>"
                "<p><a href=\"/\">Retour au site</a></p></body></html>"
            )
        )
    return RedirectResponse(article_url(art), status_code=302)


@app.get("/google/connect")
def google_connect(username: str):
    """Redirige vers le consentement Google pour connecter l'agenda."""
    if len(username) > 64 or not username.strip():
        raise HTTPException(422, "username invalide")
    try:
        return RedirectResponse(auth_url(username.strip()), status_code=302)
    except GoogleNotConnected as error:
        raise HTTPException(503, str(error)) from error


@app.get("/google/status/{username}")
def google_status(username: str):
    """Indique si l'agenda Google de ce chercheur est connecté."""
    conn = db_connect()
    try:
        connected = get_google_token(conn, username) is not None
    finally:
        conn.close()
    return {"username": username, "connected": connected}


@app.get("/google/callback")
def google_callback(error: str | None = None, code: str | None = None, state: str = ""):
    """Google rappelle ici après consentement : on stocke les tokens."""
    if error:
        return HTMLResponse(
            content=(
                "<html><body style=\"font-family:sans-serif;text-align:center;padding:3em\">"
                f"<h2>Connexion refusée</h2><p>Google a renvoyé : {error}</p></body></html>"
            ),
            status_code=400,
        )
    if not code:
        raise HTTPException(400, "Code d'autorisation manquant")
    username = (state or "").strip()
    if not username:
        raise HTTPException(400, "state (username) manquant")
    try:
        exchange_code(code, username)
    except GoogleNotConnected as e:
        return HTMLResponse(
            content=(
                "<html><body style=\"font-family:sans-serif;text-align:center;padding:3em\">"
                "<h2>Connexion impossible</h2>"
                f"<p>{e}</p>"
                "<p>Vérifie la clé API Calendar MCP activée et l'URI de redirection "
                f"« {os.environ.get('APP_BASE_URL', '')}/google/callback » dans la console Google.</p>"
                "</body></html>"
            ),
            status_code=502,
        )
    return HTMLResponse(
        content=(
            "<html><body style=\"font-family:sans-serif;text-align:center;padding:3em\">"
            "<h2>Agenda connecté.</h2>"
            "<p>Vous pouvez demander au chatbot d'ajouter des conférences "
            "à votre agenda Google.</p></body></html>"
        )
    )


@app.get("/newsletter/{username}", response_class=HTMLResponse)
def newsletter_preview(username: str):
    """Version HTML directement consultable (aperçu du mail)."""
    result = generate_newsletter(username)
    return HTMLResponse(content=result["html"])


@app.get("/health")
def health():
    try:
        conn = db_connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM articles WHERE embedding IS NOT NULL")
                count = cur.fetchone()[0]
        finally:
            conn.close()
    except psycopg2.Error as error:
        raise HTTPException(503, "PostgreSQL est indisponible.") from error
    return {"status": "ok", "articles": count}


@app.post("/chat", response_model=ChatResponse)
def post_chat(request: ChatRequest):
    try:
        return chat(
            request.message,
            [message.model_dump() for message in request.history],
            list(dict.fromkeys(request.article_ids)),
            username=request.username,
        )
    except ChatError as error:
        raise HTTPException(error.status_code, str(error)) from error
    except psycopg2.Error as error:
        raise HTTPException(503, "Impossible de lire les articles dans PostgreSQL.") from error
