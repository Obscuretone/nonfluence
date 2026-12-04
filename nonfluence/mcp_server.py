"""MCP tools shared by the local and hosted transports."""

from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

from .nira_hq import nira_documentation
from .references import classify, nira_hq_reference, resolve, stable_nira_id
from .search import search_workspace
from .store import Invalid, Missing, page_id


def make_server(store, nira, *, nira_hq=None, http_host=None):
    if store.classification != "private":
        raise PermissionError("The MCP server only opens private workspaces.")
    mcp = FastMCP(
        "Nonfluence",
        instructions=f"This connection is scoped to the '{store.space}' documentation space.",
        streamable_http_path="/mcp/",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[http_host], allowed_origins=[f"https://{http_host}"],
        ) if http_host else None,
    )
    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

    @mcp.tool(annotations=read_only, structured_output=True)
    def search_pages(query: str, limit: int = 20) -> dict[str, Any]:
        """Find pages and Nira records linked from this space by title, key or stable URL."""
        return search_workspace(store, nira_hq, query, limit)

    @mcp.tool(annotations=read_only, structured_output=True)
    def list_pages() -> dict[str, Any]:
        """List titles, stable page IDs and parent IDs in this space."""
        return {"pages": store.list_pages()}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False), structured_output=True)
    def read_page(id: str) -> dict[str, Any]:
        """Read a UUID-addressed page, including Markdown, typed references, and backlinks."""
        page, refs = store.read(id)
        return {**page, "references": resolve(refs, nira, nira_hq, nira_url=store.nira_url)}

    @mcp.tool(annotations=read_only, structured_output=True)
    def find_backlinks(
        reference: str,
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
        offset: Annotated[int, Field(ge=0, le=2**63 - 1)] = 0,
    ) -> dict[str, Any]:
        """List pages in this space linking to a page, Nira record or GitHub URL.

        Use page:<UUID>, nira:<ticket ID or key>, a Nira HQ key, UUID or permalink, or a GitHub URL.
        Results are ordered by title then page UUID. Reuse the reference and limit
        with next_offset to continue when has_more is true.
        """
        reference = reference.strip()
        ref = classify(reference, store.nira_url)
        try:
            if ref and not ref.kind.startswith("nira_hq_"):
                pages = store.sources(ref.kind, ref.target_id, limit + 1, offset=offset)
            else:
                if ref is not None:
                    refs = [ref]
                elif store.nira_url and stable_nira_id(reference):
                    refs = [nira_hq_reference(reference, kind) for kind in ("project", "issue")]
                elif store.nira_url and (ref := nira_hq_reference(reference)):
                    refs = [ref]
                else:
                    raise ToolError(
                        "INVALID_REFERENCE. Use page:<UUID>, nira:<ticket ID or key>, "
                        "a Nira HQ key, UUID or permalink, or a GitHub URL."
                    )
                pages = nira_documentation(store, nira_hq, refs, limit + 1, offset=offset)
        except Missing as error:
            raise ToolError("PAGE_NOT_FOUND. Use a page UUID visible in this space.") from error
        has_more = len(pages) > limit
        return {
            "pages": pages[:limit],
            "has_more": has_more,
            "next_offset": offset + limit if has_more else None,
        }

    if nira_hq is not None:
        @mcp.tool(annotations=read_only, structured_output=True)
        def read_nira_project(project: str) -> dict[str, Any]:
            """Read a Nira HQ project by key, UUID or permalink, with its brief, issue counts, epics and linked documentation."""
            record = nira_hq.project(project)
            ref = nira_hq_reference(record["id"], "project")
            return {**record, "documentation": nira_documentation(store, nira_hq, [ref], 50)}

        @mcp.tool(annotations=read_only, structured_output=True)
        def read_nira_ticket(ticket: str) -> dict[str, Any]:
            """Read a Nira HQ task, bug, research issue or epic by key, UUID or permalink, including linked documentation."""
            record = nira_hq.issue(ticket)
            ref = nira_hq_reference(record["id"], "issue")
            return {**record, "documentation": nira_documentation(store, nira_hq, [ref], 50)}

    @mcp.tool(annotations=read_only, structured_output=True)
    def page_history(id: str, revision: int | None = None) -> dict[str, Any]:
        """List saved revisions, or read the Markdown and metadata from one revision."""
        if revision is None:
            return {"revisions": store.history(id)}
        return store.revision(id, revision)

    if store.write:
        @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False), structured_output=True)
        def create_page(
            title: str, markdown: str, parent_id: str | None = None, request_id: str | None = None,
        ) -> dict[str, Any]:
            """Create a Markdown page. Reuse an optional request UUID for retries of the same inputs."""
            return store.create(title, markdown, parent_id, request_id)

        @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False), structured_output=True)
        def update_page(
            id: str, expected_revision: int, title: str, markdown: str,
            parent_id: str | None = None, move_to_root: bool = False,
        ) -> dict[str, Any]:
            """Replace title and Markdown at a known revision. Set parent_id or move_to_root to move."""
            if move_to_root and parent_id is not None:
                raise Invalid("Specify one destination for the page.")
            return store.update(
                page_id(id), expected_revision, title, markdown,
                parent=parent_id, move=parent_id is not None or move_to_root,
            )

    return mcp
