"""MCP server (Streamable HTTP) exposing the agent-friendly endpoints as tools, with OAuth.

It is served on its own listener (`CANVAS_API_PUBLIC_PORT`) that has nothing but /mcp, the OAuth
routes and the consent page, so it can be published (e.g. with Tailscale Funnel) without exposing
the REST API or browser control.
"""

import base64
import functools
import json
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from fastapi import HTTPException
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ImageContent, TextContent, ToolAnnotations
from pydantic import Field
from starlette.requests import Request

from .canvas import Canvas, CanvasError, SessionExpired
from .config import Settings
from .extract import extract_text
from .oauth import CanvasOAuthProvider
from .routes import (CommentRequest, FileIn, ReplyRequest, SubmitRequest, comment_on_submission, decode_files,
                     reply_to_discussion, submit_assignment)

log = logging.getLogger(__name__)

MAX_OUTPUT_CHARS = 150_000
MAX_IMAGE_BYTES = 5 * 1024 * 1024

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
POST = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
SUBMIT = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)

INSTRUCTIONS = """\
Access to the user's Canvas LMS account (courses, assignments, grades, files, quizzes), signed in as them.

- Start with get_todo for what's due, or list_courses for course ids.
- list_modules returns each item's `content` path. Read it with the matching call:
  /courses/{c}/pages/{slug} -> get_page, /courses/{c}/assignments/{a} -> get_assignment,
  /courses/{c}/discussions/{t} -> get_discussion, /courses/{c}/quizzes/{q}/review -> get_quiz_review,
  /files/{id} -> read_file. Links inside pages often point to /files/{id} too.
- read_file returns a file's text (PDF, Word, PowerPoint, Excel, code); page through long files with offset.
- canvas_get reads any Canvas REST endpoint (https://canvas.instructure.com/doc/api/) when nothing else fits.
- submit_assignment, comment_on_submission and reply_to_discussion only preview unless confirm=true.
  Show the user the preview and warnings, and send confirm=true only after they agree.
- Times are ISO 8601 in UTC; convert to the user's local time when you show them.
"""

CourseId = Annotated[int, Field(description="Canvas course id (from list_courses or get_todo)")]
AssignmentId = Annotated[int, Field(description="Canvas assignment id")]


def _json(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    if len(text) > MAX_OUTPUT_CHARS:
        text = text[:MAX_OUTPUT_CHARS] + f"\n[truncated: {len(text) - MAX_OUTPUT_CHARS} more characters; narrow the request]"
    return text


def create_mcp(settings: Settings, canvas: Canvas, provider: CanvasOAuthProvider, public_url: str,
               session_status: Callable[[], Awaitable[dict]],
               start_login: Callable[[], Awaitable[dict]]) -> FastMCP:
    mcp = FastMCP(
        name="Canvas",
        instructions=INSTRUCTIONS,
        website_url=settings.base_url,
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=public_url,
            resource_server_url=f"{public_url}/mcp",
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        ),
        stateless_http=True,
        json_response=True,
        # Every MCP request needs a bearer token, so Host/Origin checks (meant for unauthenticated
        # localhost servers) add nothing here and would reject the proxy's public hostname.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        log_level="WARNING",
    )

    @mcp.custom_route("/consent", methods=["GET", "POST"], include_in_schema=False)
    async def consent(request: Request):
        return await provider.consent(request)

    def tool(annotations: ToolAnnotations, title: str, name: str | None = None):
        """Register `fn` as a tool; return its result as compact JSON and turn errors into tool errors."""

        def register(fn):
            @functools.wraps(fn)
            async def run(**kwargs):
                try:
                    result = await fn(**kwargs)
                except SessionExpired:
                    status = await start_login()
                    raise ToolError("Canvas isn't signed in right now. An automatic sign-in was started; "
                                    f"try again in a minute. Sign-in status: {_json(status)}") from None
                except HTTPException as exc:
                    raise ToolError(_json(exc.detail)) from None
                except CanvasError as exc:
                    raise ToolError(f"Canvas returned {exc.status}: {_json(exc.detail)[:2000]}") from None
                if isinstance(result, list) and result and isinstance(result[0], (TextContent, ImageContent)):
                    return result
                return _json(result)

            mcp.tool(name=name or fn.__name__, title=title, annotations=annotations, structured_output=False)(run)
            return fn

        return register

    # ------------------------------------------------------------------ overview

    @tool(READ, "Sign-in status", "session_status")
    async def session_status_tool() -> dict:
        """Whether this server is signed in to Canvas, and the state of any sign-in in progress.
        Use it when other tools report that Canvas isn't signed in."""
        return await session_status()

    @tool(READ, "To-do")
    async def get_todo(
        days: Annotated[int, Field(ge=1, le=120, description="How many days ahead to look")] = 14,
        include_done: Annotated[bool, Field(description="Include submitted or marked-done items")] = False,
    ) -> dict:
        """Upcoming work from the Canvas planner (assignments, quizzes, discussions) with
        submitted/graded/missing flags, overdue work, and recent announcements."""
        return await canvas.todo(days, include_done)

    @tool(READ, "Courses")
    async def list_courses(
        include_past: Annotated[bool, Field(description="Include past and concluded courses")] = False,
    ) -> list:
        """The user's courses with ids, codes, terms and current scores."""
        return await canvas.courses(include_all=include_past)

    @tool(READ, "Grades")
    async def get_grades() -> list:
        """Current score and letter grade in each active course."""
        return await canvas.grades()

    @tool(READ, "Course grade breakdown")
    async def get_course_grades(course_id: CourseId) -> dict:
        """Every assignment's score, percent and status in one course, class statistics
        (mean/median/quartiles) when released, and assignment-group weights and totals."""
        return await canvas.course_grades(course_id)

    @tool(READ, "Announcements")
    async def list_announcements(
        days: Annotated[int, Field(ge=1, le=365, description="How many days back")] = 14,
        course_id: Annotated[int | None, Field(description="One course; default all active courses")] = None,
    ) -> list:
        """Recent announcements as plain text, newest first."""
        return await canvas.announcements(days, course_id)

    # --------------------------------------------------------------- assignments

    @tool(READ, "Assignments")
    async def list_assignments(
        course_id: Annotated[int | None, Field(description="One course; default all active courses")] = None,
        bucket: Annotated[
            Literal["upcoming", "past", "overdue", "unsubmitted", "ungraded", "undated", "future"] | None,
            Field(description="Filter by status")] = None,
    ) -> list:
        """Assignments and quizzes with due dates, points and the user's submission status."""
        return await canvas.all_assignments(course_id, bucket)

    @tool(READ, "Assignment details")
    async def get_assignment(course_id: CourseId, assignment_id: AssignmentId) -> dict:
        """An assignment's full description, rubric, allowed submission types and file extensions,
        attempts, and the user's submission with files, comments and history."""
        return await canvas.assignment_detail(course_id, assignment_id)

    # ------------------------------------------------------------------- content

    @tool(READ, "Modules")
    async def list_modules(course_id: CourseId) -> list:
        """A course's modules and their items. Each item's `content` path says which tool reads it."""
        return await canvas.modules(course_id)

    @tool(READ, "Page")
    async def get_page(course_id: CourseId,
                       slug: Annotated[str, Field(description="The page's url slug, e.g. 'week-1-overview'")]) -> dict:
        """A course page as plain text, with its links (file links include the file id)."""
        return await canvas.page(course_id, slug)

    @tool(READ, "Discussion")
    async def get_discussion(course_id: CourseId,
                             topic_id: Annotated[int, Field(description="Discussion topic id")]) -> dict:
        """A discussion's prompt and its threaded replies as plain text."""
        return await canvas.discussion(course_id, topic_id)

    @tool(READ, "Quizzes")
    async def list_quizzes(
        course_id: Annotated[int | None, Field(description="One course; default all active courses")] = None,
    ) -> list:
        """Quizzes (Classic and New) with due dates, scores and attempts."""
        return await canvas.all_quizzes(course_id)

    @tool(READ, "Quiz review")
    async def get_quiz_review(
        course_id: CourseId,
        quiz_id: Annotated[int, Field(description="Quiz id (not the assignment id)")],
        version: Annotated[int | None, Field(description="Attempt number; default the latest")] = None,
    ) -> dict:
        """The user's answers to a Classic Quiz, with correctness and comments where the
        instructor shows results."""
        return await canvas.quiz_review(course_id, quiz_id, version)

    # --------------------------------------------------------------------- files

    @tool(READ, "Files")
    async def list_files(
        course_id: CourseId,
        module_id: Annotated[int | None, Field(description="Only files inside this module")] = None,
        types: Annotated[str | None, Field(description="Comma-separated extensions, e.g. 'pdf,pptx'")] = None,
        match: Annotated[str | None, Field(description="Only names containing this text")] = None,
        include_images: Annotated[bool, Field(description="Include images (mostly pictures in pages)")] = False,
    ) -> dict:
        """Downloadable files in a course (Files tab, module items, and files linked from pages and
        assignments), or in one module. Read one with read_file."""
        split = [t.strip() for t in types.split(",") if t.strip()] if types else None
        if module_id:
            return await canvas.module_files(course_id, module_id, include_images, split, match)
        return await canvas.course_files(course_id, include_images, True, split, match)

    text_cache: OrderedDict[tuple[int, str | None], str | None] = OrderedDict()

    @tool(READ, "Read file")
    async def read_file(
        file_id: Annotated[int, Field(description="Canvas file id, e.g. from list_files or a /files/{id} link")],
        offset: Annotated[int, Field(ge=0, description="Character offset to continue a long file")] = 0,
        max_chars: Annotated[int, Field(ge=1000, le=100_000, description="Characters to return")] = 40_000,
    ):
        """A course file's text: PDF, Word, PowerPoint, Excel, plain text and code. Images come back
        as images. Long files are returned in parts; call again with `offset` set to `next_offset`."""
        info = await canvas.file_info(file_id)
        content_type = info.get("content_type") or ""
        key = (file_id, info.get("updated_at"))
        if key in text_cache:
            text_cache.move_to_end(key)
            text = text_cache[key]
        else:
            if content_type.startswith("image/") and (info.get("size") or 0) <= MAX_IMAGE_BYTES:
                _, data = await canvas.download(file_id)
                return [TextContent(type="text", text=_json({"file": info})),
                        ImageContent(type="image", data=base64.b64encode(data).decode(), mimeType=content_type)]
            _, data = await canvas.download(file_id)
            try:
                text = extract_text(info.get("name"), content_type, data)
            except Exception as exc:
                log.warning("could not extract text from file %s: %s", file_id, exc)
                raise ToolError(f"Couldn't read {info.get('name')}: {exc}") from None
            text_cache[key] = text
            while len(text_cache) > 8:
                text_cache.popitem(last=False)
        if text is None:
            return {"file": info, "text": None,
                    "note": f"Text can't be extracted from {content_type or 'this file type'}."}
        chunk = text[offset:offset + max_chars]
        end = offset + len(chunk)
        return {"file": info, "total_chars": len(text), "offset": offset,
                "next_offset": end if end < len(text) else None, "text": chunk}

    # ------------------------------------------------------------------ raw REST

    @tool(READ, "Canvas REST GET")
    async def canvas_get(
        path: Annotated[str, Field(description="Canvas REST path, e.g. '/api/v1/users/self/profile'")],
        params: Annotated[dict[str, str | list[str]] | None, Field(
            description="Query parameters; a list repeats the key, e.g. {'include[]': ['submission']}")] = None,
        all_pages: Annotated[bool, Field(description="Follow pagination and merge list results")] = False,
    ) -> Any:
        """GET any Canvas REST API endpoint (https://canvas.instructure.com/doc/api/) as the user.
        Read-only. Use it when no other tool covers what you need."""
        path = "/" + path.strip().lstrip("/")
        if not path.startswith("/api/v1/") or ".." in path or not re.fullmatch(r"[\w\-./:@%~+]*", path):
            raise ToolError("path must be a Canvas REST path starting with /api/v1/")
        query = [(k, item) for k, v in (params or {}).items() for item in (v if isinstance(v, list) else [v])]
        if all_pages:
            return await canvas.get_all(path, query, max_pages=20)
        return await canvas.get(path, query)

    # ---------------------------------------------------------------- submitting

    @tool(SUBMIT, "Submit assignment", "submit_assignment")
    async def submit_assignment_tool(
        course_id: CourseId,
        assignment_id: AssignmentId,
        body: Annotated[str | None, Field(description="Text or HTML, for text-entry assignments")] = None,
        url: Annotated[str | None, Field(description="A link, for website-URL assignments")] = None,
        files: Annotated[list[FileIn] | None, Field(description="Files to upload, base64-encoded")] = None,
        comment: Annotated[str | None, Field(description="Optional comment for the instructor")] = None,
        confirm: Annotated[bool, Field(description="false = preview only; true = really submit")] = False,
    ) -> dict:
        """Submit an assignment. With confirm=false (the default) nothing is sent: it checks the
        submission type, file extensions, attempts, lock and due date and returns a preview with
        warnings. Show that to the user, and only submit with confirm=true once they approve."""
        req = SubmitRequest(body=body, url=url, files=files or [], comment=comment, confirm=confirm)
        return await submit_assignment(canvas, course_id, assignment_id, req, decode_files(req.files))

    @tool(POST, "Comment on submission", "comment_on_submission")
    async def comment_on_submission_tool(
        course_id: CourseId,
        assignment_id: AssignmentId,
        text: Annotated[str, Field(min_length=1, description="Comment text (the instructor sees it)")],
        confirm: Annotated[bool, Field(description="false = preview only; true = really post")] = False,
    ) -> dict:
        """Add a comment to the user's submission for an assignment. Previews unless confirm=true."""
        return await comment_on_submission(canvas, course_id, assignment_id,
                                           CommentRequest(text=text, confirm=confirm))

    @tool(POST, "Reply to discussion", "reply_to_discussion")
    async def reply_to_discussion_tool(
        course_id: CourseId,
        topic_id: Annotated[int, Field(description="Discussion topic id")],
        message: Annotated[str, Field(min_length=1, description="Reply text or HTML (the class sees it)")],
        confirm: Annotated[bool, Field(description="false = preview only; true = really post")] = False,
    ) -> dict:
        """Post a reply to a course discussion. Previews unless confirm=true."""
        return await reply_to_discussion(canvas, course_id, topic_id,
                                         ReplyRequest(message=message, confirm=confirm))

    return mcp
