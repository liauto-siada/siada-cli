"""Read Journal objects, update topics/goals and manage their tag relationships."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

TIMEOUT_SECONDS = 5
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
ENTRY_FIELDS = (
    "id", "record_type", "content", "tags", "create_time", "occurred_time",
    "important", "important_meaning",
)


class JournalError(Exception):
    def __init__(self, code: str, message: str, **details: object) -> None:
        super().__init__(message)
        self.result = {"code": code, "message": message, **details}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Keep record retrieval on the listener discovered from the local owner.
        return None


def discover_service() -> str:
    try:
        from siada.foundation.ipc_client import DaemonIPCClient
    except ImportError as exc:
        raise JournalError(
            "siada_environment_required",
            "Use the Python environment running siada-cli; in a checkout use poetry run python.",
        ) from exc
    client = DaemonIPCClient(timeout=TIMEOUT_SECONDS)
    try:
        if not client.connect():
            raise JournalError("journal_unavailable", "The local Siada service is not running.")
        status = client.proactive_web_status()
    finally:
        client.disconnect()
    if not status or status.get("http_ready") is not True or status.get("business_ready") is not True:
        raise JournalError("journal_unavailable", "The local Journal service is not ready.")
    url = status.get("url")
    try:
        parsed = urlsplit(url) if isinstance(url, str) else None
        valid = (
            parsed is not None and parsed.scheme == "http"
            and parsed.hostname in {"127.0.0.1", "localhost"}
            and parsed.port is not None and 1 <= parsed.port <= 65535
            and parsed.username is None and parsed.password is None
            and parsed.path in {"", "/"} and not parsed.query and not parsed.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise JournalError("invalid_service_address", "Siada reported an invalid local Journal address.")
    return url.rstrip("/")


def read_json(
    base_url: str, path: str, parameters: dict | None = None,
    *, method: str = "GET", data: dict | None = None,
) -> dict:
    url = base_url + path
    if parameters:
        url += "?" + urlencode(parameters, doseq=True)
    # Local traffic must bypass system proxies and must not follow redirects.
    opener = build_opener(ProxyHandler({}), NoRedirect())
    headers = {"Accept": "application/json"}
    body = None
    if data is not None:
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
        # Use the discovered listener's origin, as required by its write boundary.
        headers["Origin"] = base_url
    try:
        with opener.open(Request(url, data=body, headers=headers, method=method), timeout=TIMEOUT_SECONDS) as response:
            payload = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        try:
            with exc:
                payload = exc.read(MAX_RESPONSE_BYTES + 1)
        except (HTTPException, URLError, OSError) as read_error:
            raise JournalError(
                "journal_unreachable", "Could not read from the local Journal service.",
            ) from read_error
        try:
            error = json.loads(payload)
        except (ValueError, UnicodeError):
            error = {}
        if not isinstance(error, dict):
            error = {}
        raise JournalError(
            error.get("code", "journal_http_error"),
            error.get("message", "The Journal service rejected the query."),
            http_status=exc.code,
        ) from exc
    except (HTTPException, URLError, OSError) as exc:
        raise JournalError("journal_unreachable", "Could not read from the local Journal service.") from exc
    if len(payload) > MAX_RESPONSE_BYTES:
        raise JournalError("response_too_large", "Journal response is too large; narrow the search or page size.")
    try:
        result = json.loads(payload)
    except (ValueError, UnicodeError) as exc:
        raise JournalError("invalid_response", "The Journal service returned invalid JSON.") from exc
    if not isinstance(result, dict):
        raise JournalError("invalid_response", "The Journal service returned an unexpected response.")
    return result


def record(entry: dict) -> dict:
    return {key: entry[key] for key in ENTRY_FIELDS}


def listing(base_url: str, args: argparse.Namespace) -> dict:
    parameters = {key: value for key, value in {
        "type": args.type, "query": args.query, "limit": args.limit, "offset": args.offset,
        "tag": args.tag, "important": args.important, "start": args.start, "end": args.end,
        "time_field": args.time_field, "lifecycle": args.lifecycle, "category": args.category,
    }.items() if value is not None}
    response = read_json(base_url, "/api/journal/search", parameters)
    if (
        not isinstance(response.get("items"), list)
        or any(not isinstance(item, dict) for item in response["items"])
        or any(type(response.get(key)) is not int for key in ("total", "limit", "offset"))
        or type(response.get("has_more")) is not bool
    ):
        raise JournalError("invalid_response", "The Journal service returned invalid pagination.")
    return response


def update(base_url: str, args: argparse.Namespace) -> dict:
    if args.type not in {"topic", "goal"}:
        raise JournalError("unsupported_update", "Only topics and goals can be updated.")
    data = args.data
    if args.type == "topic":
        path = f"/api/topics/{args.id}"
        method = "PATCH"
        if "content" in data:
            path += "/content"
            method = "PUT"
        return read_json(base_url, path, method=method, data=data)
    path = f"/api/goals/{args.id}"
    if args.part != "object":
        path += f"/plans/{args.part}"
    response = read_json(base_url, path, method="PATCH" if args.part == "object" else "PUT", data=data)
    if args.part != "object":
        return read_json(base_url, path)
    return response


def query(args: argparse.Namespace) -> dict:
    base_url = discover_service()
    if args.command == "tags":
        parameters = {"type": args.type, "id": args.id} if args.type is not None else None
        return read_json(base_url, "/api/journal/tags", parameters)
    if args.command == "tag-applications":
        return read_json(base_url, f"/api/journal/tags/{args.id}/applications")
    if args.command in {"link-tag", "unlink-tag"}:
        return read_json(base_url, "/api/journal/tag-relations",
                         method="POST" if args.command == "link-tag" else "DELETE",
                         data={"application_type": args.type, "application_id": args.id,
                               "tag_id": args.tag_id})
    if args.command in {"search", "list"}:
        return listing(base_url, args)
    if args.command == "update":
        return update(base_url, args)
    if args.command == "get":
        if args.type == "topic":
            return read_json(base_url, f"/api/topics/{args.id}/content")
        if args.type == "goal":
            path = f"/api/goals/{args.id}"
            if args.part != "object":
                path += f"/plans/{args.part}"
            return read_json(base_url, path)
        response = read_json(base_url, f"/api/entries/{args.id}")
        recording = response["recording"]
        return {"entry": record(response["entry"]),
                "recording_state": {key: recording.get(key) for key in ("status", "phase", "error")}
                if recording else None}
    response = read_json(base_url, f"/api/entries/{args.id}/recording")
    return {"entry_id": args.id, "hasRecording": response["hasRecording"],
            "sources": [entry if entry.get("deleted") else record(entry) for entry in response["sources"]],
            "messages": response["messages"]}


def date(value: str) -> str:
    try:
        if datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") != value:
            raise ValueError()
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use a valid YYYY-MM-DD date.") from exc
    return value


def positive_id(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use a positive SQLite record ID.") from exc
    if not 1 <= number <= 2**63 - 1:
        raise argparse.ArgumentTypeError("Use a positive SQLite record ID.")
    return number


def reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    for command in ("search", "list"):
        listing = commands.add_parser(command, help="Search text." if command == "search" else "List recent objects.")
        listing.add_argument("--type", choices=("entry", "topic", "goal"), default="entry")
        if command == "search":
            listing.add_argument("--query", action="append", help="Repeat for OR matching of literal substrings.")
        else:
            listing.set_defaults(query=None)
        listing.add_argument("--tag", help="Entry only: exact tag match.")
        listing.add_argument("--important", choices=("true", "false"), help="Entry only.")
        listing.add_argument("--lifecycle", choices=("pending", "active", "completed"), help="Goal only.")
        listing.add_argument("--category", help="Goal only: exact category match.")
        listing.add_argument("--start", type=date, help="Inclusive date; topics/goals use updated_at.")
        listing.add_argument("--end", type=date, help="Inclusive end date.")
        listing.add_argument("--time-field", choices=("create_time", "occurred_time"), help="Entry only; default create_time.")
        listing.add_argument("--limit", type=int, choices=range(1, 201), default=10, metavar="1..200")
        listing.add_argument("--offset", type=int, default=0)
    for command in ("get", "update"):
        subparser = commands.add_parser(command, help="Read full object." if command == "get" else "Update from a JSON file.")
        subparser.add_argument("id", type=positive_id)
        if command == "update":
            subparser.add_argument("--type", choices=("topic", "goal"), required=True)
        else:
            subparser.add_argument("--type", choices=("entry", "topic", "goal"), default="entry")
        subparser.add_argument("--part", choices=("object", "overview", "detailed"), default="object", help="Goal plans only.")
        if command == "update":
            subparser.add_argument("--data-file", required=True, type=Path, help="JSON object using the existing API update fields.")
    sources = commands.add_parser("sources", help="Read original entry sources and conversation.")
    sources.add_argument("id", type=positive_id)
    tags = commands.add_parser("tags", help="List all tags, or tags assigned to a topic or goal.")
    tags.add_argument("--type", choices=("topic", "goal"))
    tags.add_argument("--id", type=positive_id)
    applications = commands.add_parser("tag-applications", help="Read the topics and goals assigned a tag.")
    applications.add_argument("id", type=positive_id)
    for command in ("link-tag", "unlink-tag"):
        relation = commands.add_parser(command, help="Assign a tag." if command == "link-tag" else "Remove one tag assignment.")
        relation.add_argument("--type", choices=("topic", "goal"), required=True)
        relation.add_argument("--id", type=positive_id, required=True)
        relation.add_argument("--tag-id", type=positive_id, required=True)
    return result


def main(argv: list[str] | None = None) -> int:
    arguments = parser()
    args = arguments.parse_args(argv)
    if args.command == "tags" and (args.type is None) != (args.id is None):
        arguments.error("tags requires both --type and --id, or neither.")
    if args.command in {"search", "list"}:
        if args.offset < 0:
            arguments.error("--offset must be nonnegative.")
        if args.start and args.end and args.start > args.end:
            arguments.error("--start must not be later than --end.")
        if args.type != "entry" and any(value is not None for value in (args.tag, args.important, args.time_field)):
            arguments.error("--tag, --important and --time-field apply only to entries.")
        if args.type != "goal" and (args.lifecycle is not None or args.category is not None):
            arguments.error("--lifecycle and --category apply only to goals.")
        if args.query and any(not term.strip() for term in args.query):
            arguments.error("--query must not be blank.")
    if args.command in {"get", "update"} and args.type != "goal" and args.part != "object":
        arguments.error("--part overview/detailed applies only to goals.")
    if args.command == "update":
        try:
            args.data = json.loads(args.data_file.read_text(encoding="utf-8"),
                                   parse_constant=reject_json_constant)
        except (OSError, ValueError, UnicodeError):
            arguments.error("--data-file must contain a readable, valid JSON object.")
        if not isinstance(args.data, dict) or not args.data:
            arguments.error("--data-file must contain a nonempty JSON object.")
    try:
        result = query(args)
    except JournalError as exc:
        print(json.dumps(exc.result, ensure_ascii=False))
        return 1
    except (KeyError, TypeError, AttributeError):
        print(json.dumps({"code": "invalid_response", "message": "Unexpected Journal response fields."}))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())