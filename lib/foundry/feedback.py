"""The PR feedback the address stage has to triage, fetched from GitHub with `gh` and filtered by fixed rules.
Read-only: nothing is ever written to GitHub.

Comment bodies are untrusted data. They're passed through verbatim.
"""
import json
import re
import subprocess
from collections import Counter

PR_URL = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/pull/(\d+)")

# Bots whose comments are code review. GraphQL gives a Bot's login without the `[bot]` suffix that REST adds.
# github-actions is left out: any workflow can post as it.
REVIEW_BOTS = {"sophia", "sophia-review", "copilot-pull-request-reviewer", "coderabbitai", "claude",
               "github-advanced-security"}
FACTORY_PREFIX = "code-foundry:"
# Earlier comments sent per thread: the opening one and the latest. Any left out are counted in `omitted`.
MAX_CONTEXT = 10

PAGE_INFO = "pageInfo{hasNextPage endCursor}"
COMMENT_FIELDS = "id url body author{login __typename}"
REVIEW_FIELDS = COMMENT_FIELDS + " state"  # IssueComment has no `state`
PR_QUERY = ("query($o:String!,$n:String!,$p:Int!,$c:String){repository(owner:$o,name:$n){pullRequest(number:$p)"
            "{%s(first:100,after:$c){" + PAGE_INFO + " nodes{%s}}}}}")
THREAD_COMMENTS = "comments(first:100%s){" + PAGE_INFO + " nodes{" + REVIEW_FIELDS + "}}"
THREADS_QUERY = PR_QUERY % ("reviewThreads", "id isResolved isOutdated path line originalLine " + THREAD_COMMENTS % "")
REVIEWS_QUERY = PR_QUERY % ("reviews", REVIEW_FIELDS)
COMMENTS_QUERY = PR_QUERY % ("comments", COMMENT_FIELDS)
MORE_THREAD_COMMENTS_QUERY = ("query($id:ID!,$c:String){node(id:$id){... on PullRequestReviewThread{"
                              + THREAD_COMMENTS % ",after:$c" + "}}}")


def _gh(args: list[str]) -> dict:
    out = subprocess.run(["gh", *args], capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout).strip() or "gh failed")
    return json.loads(out.stdout)


def _query(gh, query: str, variables: list[str], cursor: str | None) -> dict:
    after = ["-f", f"c={cursor}"] if cursor else []
    response = gh(["api", "graphql", "-f", f"query={query}", *variables, *after])
    if response.get("errors"):
        raise RuntimeError("GraphQL: " + "; ".join(str(e.get("message")) for e in response["errors"]))
    return response["data"]


def all_nodes(gh, query: str, variables: list[str], connection, cursor: str | None = None) -> list[dict]:
    """Every node from `cursor` on. `connection` picks the paged connection out of the response data."""
    nodes = []
    while True:
        page = connection(_query(gh, query, variables, cursor))
        nodes += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return nodes
        cursor = page["pageInfo"]["endCursor"]


def _all_thread_comments(gh, thread: dict) -> list[dict]:
    first = thread["comments"]
    if not first["pageInfo"]["hasNextPage"]:
        return first["nodes"]
    rest = all_nodes(gh, MORE_THREAD_COMMENTS_QUERY, ["-f", f"id={thread['id']}"],
                     lambda data: data["node"]["comments"], first["pageInfo"]["endCursor"])
    return first["nodes"] + rest


def fetch(pr_url: str, gh=_gh) -> dict:
    """Everything said on the PR, unfiltered: review threads with all their comments, reviews and issue comments."""
    match = PR_URL.match(pr_url or "")
    if not match:
        raise ValueError(f"not a GitHub PR URL: {pr_url!r}")
    owner, name, number = match.groups()
    variables = ["-f", f"o={owner}", "-f", f"n={name}", "-F", f"p={number}"]

    def pr_nodes(query: str, field: str) -> list[dict]:
        return all_nodes(gh, query, variables, lambda data: data["repository"]["pullRequest"][field])

    threads = pr_nodes(THREADS_QUERY, "reviewThreads")
    return {
        "threads": [{**t, "comments": _all_thread_comments(gh, t)} for t in threads],
        "reviews": pr_nodes(REVIEWS_QUERY, "reviews"),
        "comments": pr_nodes(COMMENTS_QUERY, "comments"),
    }


def _is_factory_reply(comment: dict) -> bool:
    return comment["body"].lstrip().startswith(FACTORY_PREFIX)


def _is_ignored_bot(author: dict | None) -> bool:
    """A deleted user has no author, and is kept."""
    if not author:
        return False
    login = author["login"]
    is_bot = author.get("__typename") == "Bot" or login.endswith("[bot]")
    return is_bot and login.removesuffix("[bot]") not in REVIEW_BOTS


def is_pending(comment: dict) -> bool:
    return comment.get("state") == "PENDING"


def _thread_line(thread: dict) -> int | None:
    """GitHub nulls `line` on outdated threads. `originalLine` is the line in the diff the comment was made on."""
    line = thread.get("line")
    if line is None and thread.get("isOutdated"):
        return thread.get("originalLine")
    return line


def _item(comment: dict, kind_hint: str, thread: dict | None = None) -> dict:
    thread = thread or {}
    return {
        "id": comment["id"],
        "thread_id": thread.get("id"),
        "url": comment["url"],
        "author": (comment["author"] or {}).get("login"),
        "path": thread.get("path"),
        "line": _thread_line(thread),
        "body": comment["body"],
        "kind_hint": kind_hint,
        "outdated": thread.get("isOutdated", False),
    }


def _unaddressed(raw: dict, handled: set[str]) -> list[tuple]:
    """(comment, kind_hint, thread) for everything nobody has dealt with, whoever wrote it.

    Rules apply per comment, so a human's answer to a factory reply is kept. `handled` holds comment ids; a thread id
    in it drops that whole thread. Unsubmitted (PENDING) reviews and comments are dropped because they're drafts.
    """
    open_threads = [t for t in raw["threads"] if not t["isResolved"] and t["id"] not in handled]
    candidates = [
        *((comment, "thread", thread) for thread in open_threads for comment in thread["comments"]),
        *((review, "review", None) for review in raw["reviews"] if review["body"].strip()),
        *((comment, "comment", None) for comment in raw["comments"]),
    ]
    return [(comment, kind, thread) for comment, kind, thread in candidates
            if not (comment["id"] in handled or is_pending(comment) or _is_factory_reply(comment))]


def _context_entry(comment: dict, item_ids: set[str]) -> dict:
    """An item is only referred to, so no body is sent twice."""
    if comment["id"] in item_ids:
        return {"item": comment["id"]}
    return {"author": (comment["author"] or {}).get("login"), "body": comment["body"]}


def _earlier_comments(comments: list[dict], item_ids: set[str]) -> dict | None:
    """What led up to the thread's last item, in thread order. None when the items alone already show it."""
    last_item = max((index for index, c in enumerate(comments) if c["id"] in item_ids), default=0)
    earlier = comments[:last_item]
    if all(c["id"] in item_ids for c in earlier):
        return None
    kept = earlier if len(earlier) <= MAX_CONTEXT else [earlier[0], *earlier[1 - MAX_CONTEXT:]]
    return {"omitted": len(earlier) - len(kept), "comments": [_context_entry(c, item_ids) for c in kept]}


def _submitted(comments: list[dict]) -> list[dict]:
    return [comment for comment in comments if not is_pending(comment)]


def thread_context(threads: list[dict], items: list[dict]) -> dict:
    """Read-only background for thread items, once per thread id. It includes comments that were filtered out,
    except PENDING ones: drafts are never sent.
    """
    item_ids = {item["id"] for item in items}
    found = {t["id"]: _earlier_comments(_submitted(t["comments"]), item_ids) for t in threads}
    return {thread_id: context for thread_id, context in found.items() if context}


def collect(pr_url: str, handled: list[str], gh=_gh) -> dict:
    raw = fetch(pr_url, gh)
    items, ignored_bots = [], Counter()
    for comment, kind, thread in _unaddressed(raw, set(handled)):
        if _is_ignored_bot(comment["author"]):
            ignored_bots[comment["author"]["login"]] += 1
        else:
            items.append(_item(comment, kind, thread))
    return {"pr": pr_url, "count": len(items), "items": items, "context": thread_context(raw["threads"], items),
            "ignored_bots": dict(ignored_bots)}
