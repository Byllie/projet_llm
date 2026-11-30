"""Client MCP (transport streamable HTTP) pour les serveurs externes.

Sert de pont entre le chatbot (synchrone) et les serveurs MCP :
  - cfp-mcp : recherche de conférences (Call For Papers MCP, conteneur local)
  - Agenda Google : serveur MCP hébergé par Google
    (https://calendarmcp.googleapis.com/mcp/v1self), appelé avec le token
    OAuth de l'utilisateur en en-tête Authorization Bearer.

La découverte des tools est dynamique (tools/list) : on ne dépend pas du
nommage interne d'un serveur en particulier.
"""

import asyncio
import json
import os
import re

CFP_MCP_URL = os.environ.get("CFP_MCP_URL", "http://cfp-mcp:8000/mcp")
GOOGLE_CALENDAR_MCP_URL = os.environ.get(
    "GOOGLE_CALENDAR_MCP_URL", "https://calendarmcp.googleapis.com/mcp/v1self"
)


class McpUnavailable(Exception):
    """Le serveur MCP est injoignable ou mal configuré."""


def _streamable_http_client(url, headers=None):
    """Retourne le contexte client streamable HTTP, avec en-têtes optionnels.

    Le SDK mcp a changé de nom en cours de route : streamablehttp_client
    (supporte headers) puis streamable_http_client (alias qui les ignore).
    """
    from mcp.client import streamable_http

    factory = getattr(
        streamable_http, "streamablehttp_client", None
    ) or streamable_http.streamable_http_client
    kwargs = {"headers": headers} if headers else {}
    return factory(url, **kwargs)


async def _call_tool(url, tool, arguments, headers=None):
    from mcp import ClientSession

    async with _streamable_http_client(url, headers=headers) as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, arguments)
            return result


async def _list_tools(url, headers=None):
    from mcp import ClientSession

    async with _streamable_http_client(url, headers=headers) as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.list_tools()
            return [tool.name for tool in result.tools]


def _extract_json(result):
    """Le résultat MCP est une liste de contenus texte ; on renvoie le JSON."""
    for content in getattr(result, "content", []):
        text = getattr(content, "text", None)
        if text:
            try:
                return json.loads(text)
            except ValueError:
                continue
    raise McpUnavailable("Le serveur MCP a renvoyé une réponse illisible.")


def call_mcp_tool(url, tool, arguments, headers=None):
    """Appelle un tool d'un serveur MCP et retourne son contenu JSON."""
    try:
        result = asyncio.run(_call_tool(url, tool, arguments, headers=headers))
    except McpUnavailable:
        raise
    except Exception as error:
        raise McpUnavailable(
            "Le serveur MCP est injoignable ou mal configuré : " + str(error)[:200]
        ) from error
    if getattr(result, "isError", False):
        raise McpUnavailable("Le serveur MCP a signalé une erreur d'exécution.")
    return _extract_json(result)


def list_mcp_tools(url, headers=None):
    """Liste les tools exposés par un serveur MCP (pour la découverte)."""
    try:
        return asyncio.run(_list_tools(url, headers=headers))
    except Exception as error:
        raise McpUnavailable(
            "Le serveur MCP est injoignable ou mal configuré : " + str(error)[:200]
        ) from error


def find_tool_matching(url, pattern, headers=None):
    """Retourne le premier tool dont le nom matche l'expression régulière."""
    tools = list_mcp_tools(url, headers=headers)
    for name in tools:
        if re.search(pattern, name, re.IGNORECASE):
            return name
    raise McpUnavailable(
        f"Aucun tool ne correspond à « {pattern} » sur le serveur MCP (tools : {tools[:8]})."
    )
