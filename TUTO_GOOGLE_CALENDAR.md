# Tuto : connecter l'agenda Google au chatbot (serveur MCP officiel Google)

Objectif : pouvoir dire au chatbot « ajoute cette conférence à mon agenda ».
L'API appelle directement le **serveur MCP Calendar hébergé par Google**
(`https://calendarmcp.googleapis.com/mcp/v1self`) avec le token OAuth du
chercheur : aucun conteneur MCP d'agenda à faire tourner, et le chatbot ne
parle qu'au protocole MCP.

Durée : environ 10 minutes, une seule fois.

---

## Étape 1 — Projet Google Cloud (5 min)

1. Ouvrez https://console.cloud.google.com/ et sélectionnez votre projet.
2. Activez la clé **Calendar MCP API** :
   https://console.cloud.google.com/flows/enableapi?apiid=calendarmcp.googleapis.com
   (ce n'est **pas** la classique « Google Calendar API » — c'est bien la
   version MCP. Laisser les deux activées ne pose pas de problème.)
3. Menu **API et services > Écran de consentement OAuth** :
   - Type : **Externe**, renseignez nom et email ;
   - **Comptes de test** : ajoutez l'adresse du compte Google dont l'agenda
     servira (sinon Google refuse le consentement) ;
   - le mode *Test* suffit, pas besoin de publier l'application.
4. Menu **API et services > Identifiants > Créer des identifiants > ID client OAuth** :
   - Type d'application : **Application Web** ;
   - **URI de redirection autorisés** : ajoutez
     `http://localhost:8000/google/callback` (ou `APP_BASE_URL/google/callback`
     si l'API est exposée ailleurs) ;
   - Dans le détail du client, cochez **« Utiliser ce client pour un agent
     basé sur l'IA »** (*agentic*) — obligatoire pour les serveurs MCP
     Workspace (au plus tard en novembre 2026) ;
   - copiez **ID client** et **Secret client**.

> Astuce : la console propose un « Quick setup » qui fait les étapes 2 à 4
> d'un coup : https://console.cloud.google.com/auth/overview/personal?apis=ws,wsmcp,tasksmcp&clientType=web&isAgent=true

## Étape 2 — Configuration locale (1 min)

Dans le `.env` du projet :

```
GOOGLE_CLIENT_ID=xxxxx.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=GOCSPX-xxxxx
```

Le `.env` est ignoré par git ; `.env.sample` montre les clés attendues.

## Étape 3 — Connexion de l'agenda (2 min)

Redémarrez la stack si besoin (`docker compose up -d --build api`), puis dans
le navigateur :

```
http://localhost:8000/google/connect?username=votre_username
```

Google affiche l'écran de consentement (scopes Agenda) ; après validation,
la page « Agenda connecté. » s'affiche. Le refresh token est stocké dans la
table `google_tokens` (rattaché au profil).

## Étape 4 — Utilisation via le chatbot

Dans le chat du site (connecté avec le même username) :

> « Cherche des conférences sur les chats. »
> « Ajoute la première à mon agenda. » → le chatbot propose l'événement,
> vous confirmez (human-in-the-loop), l'événement apparaît dans Google Agenda.

Si l'agenda n'est pas encore connecté, le chatbot le dit et donne le lien
`/google/connect`.

## Détails techniques

- Serveur MCP : `https://calendarmcp.googleapis.com/mcp/v1self` (endpoint
  « self », sans *form elicitation*, compatible avec un client MCP standard).
- Transport : streamable HTTP ; l'API envoie l'access token OAuth du
  chercheur en en-tête `Authorization: Bearer`.
- Tools découverts dynamiquement : `create_event`, `list_events`,
  `list_calendars`, `search_events`, `suggest_time`, etc.
- Tokens : `google_oauth.py` fait l'échange de code et le refresh automatique ;
  stockage dans la table `google_tokens` (voir `bd.py`).
- Pour déconnecter un compte : supprimer sa ligne dans `google_tokens`.
