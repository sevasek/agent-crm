"""/api/v1 delegated tasks: list, read, create, update, complete.

Deal-scoped work handed to an agent or a person. Creating or moving a task to `delegated`
with the default owner fires the task webhook once, exactly as the service does.
Tasks are records (`write`). There is no delete: finish a task with `complete` or set
`status` to `cancelled`.
"""

from typing import Annotated, Literal

from fastapi.responses import JSONResponse
from pydantic import BeforeValidator

from app.routers.api_common import (
    ApiModel, DbInt, DEFAULT_LIMIT, LimitQ, OffsetQ, Out, api_router, json_error, slice_page,
)
from app.serialize import deal_brief, delegated_task_brief, partner_brief
from app.services.deals import get_deal
from app.services.delegated_tasks import (
    TASK_STATUSES, clean_task_owner, complete_task, create_task, get_task, list_tasks, update_task,
)
from app.services.partners import get_partner
from app.services.staleness import parse_action_date

router = api_router(tags=["delegated-tasks"])


def _lower(value):
    """Empty means no filter."""
    return (value.strip().lower() or None) if isinstance(value, str) else value

StatusQ = Annotated[
    Literal["proposed", "delegated", "done", "cancelled"] | None, BeforeValidator(_lower),
]

_MESSAGES = {
    "invalid_owner": "owner must be a slug: letters, digits, hyphens",
    "invalid_status": f"status must be one of: {', '.join(TASK_STATUSES)}",
    "invalid_due_date": "due_date must be a date such as 2026-12-01",
    "title_required": "title is required",
    "deal_lost": "Restore the deal record before adding a task.",
}


class TaskBrief(Out):
    id: int
    deal_id: int | None = None
    title: str | None = None
    owner: str | None = None
    status: str | None = None


class TaskList(Out):
    tasks: list[TaskBrief]
    has_more: bool


class TaskOne(Out):
    task: TaskBrief
    webhook: dict | None = None


class TaskCreated(TaskOne):
    status: str
    partner: dict | None = None


class TaskDetail(Out):
    task: TaskBrief
    partner: dict | None = None
    deal: dict | None = None


class TaskDone(Out):
    task: TaskBrief


class TaskCreate(ApiModel):
    deal_id: DbInt
    title: str
    brief: str | None = None
    owner: str | None = None
    status: str | None = None
    due_date: str | None = None
    created_by: str | None = None


class TaskUpdate(ApiModel):
    """Only the fields you send change. `null` clears `brief`, `result_notes` and `due_date`;
    `title`, `status` and `owner` cannot be null."""
    title: str = None  # not nullable: an explicit null is a 422
    status: str = None
    owner: str = None
    brief: str | None = None
    result_notes: str | None = None
    due_date: str | None = None


class TaskComplete(ApiModel):
    result_notes: str | None = None


def _fail(code, status=422):
    return json_error(code, status, message=_MESSAGES.get(code, code))


def _bad_date(value):
    return bool(value) and parse_action_date(value) is None


@router.get("/delegated-tasks", response_model=TaskList)
def list_delegated_tasks(
    owner: str | None = None,
    status: StatusQ = None,
    deal_id: DbInt | None = None,
    due_only: bool = False,
    limit: LimitQ = DEFAULT_LIMIT,
    offset: OffsetQ = 0,
):
    """Tasks ordered by due date. The default-owner agent polls with `owner=<slug>&status=delegated`. `due_only=true` is due today or earlier. Each task carries its webhook delivery state."""
    if owner and not clean_task_owner(owner):
        return _fail("invalid_owner")
    rows = list_tasks(owner=owner, status=status, deal_id=deal_id, due_only=due_only)
    page, has_more = slice_page(rows, limit, offset)
    return {"tasks": [delegated_task_brief(t) for t in page], "has_more": has_more}


@router.get("/delegated-tasks/{task_id}", response_model=TaskDetail)
def read_delegated_task(task_id: DbInt):
    """One task with its webhook delivery log (`notified`, `notified_at`, `last_attempt_at`, `last_error`), its partner and its deal."""
    task = get_task(task_id)
    if not task:
        return json_error("not_found", 404)
    return {
        "task": delegated_task_brief(task),
        "partner": partner_brief(get_partner(task["partner_id"])),
        "deal": deal_brief(get_deal(task["deal_id"])),
    }


@router.post(
    "/delegated-tasks", status_code=201, response_model=TaskCreated,
    responses={200: {"model": TaskCreated, "description": "An open task with the same deal, title and owner exists: returned with status `existing`"}},
)
def create_delegated_task(body: TaskCreate):
    """Hand deal-scoped work to an agent or person. `owner` defaults to DELEGATE_DEFAULT_OWNER (agent) and `status` to `delegated` for that owner, `proposed` for anyone else. Idempotent on deal, title and owner while the task is open (200 `existing`). A default-owner `delegated` task POSTs the task webhook once; see `webhook`."""
    deal = get_deal(body.deal_id)
    if not deal:
        return json_error("deal_not_found", 422, message="No deal with that id.")
    title = body.title.strip()
    if not title:
        return _fail("title_required")
    if _bad_date(body.due_date):
        return _fail("invalid_due_date")
    task, error, created = create_task(
        body.deal_id, title,
        brief=body.brief or "",
        owner=body.owner,
        status=(body.status or "").strip() or None,
        due_date=(body.due_date or "").strip() or None,
        created_by=(body.created_by or "").strip() or "agent",
    )
    if error:
        return _fail(error, 409 if error == "deal_lost" else 422)
    payload = {
        "status": "created" if created else "existing",
        "task": delegated_task_brief(task),
        "webhook": task.get("webhook"),
        "partner": partner_brief(get_partner(deal["partner_id"])),
    }
    return payload if created else JSONResponse(payload)


@router.patch("/delegated-tasks/{task_id}", response_model=TaskOne)
def update_delegated_task(task_id: DbInt, body: TaskUpdate):
    """Update a task. Moving `status` to `delegated` with the default owner fires the task webhook once; see `webhook`."""
    if not get_task(task_id):
        return json_error("not_found", 404)
    sent = body.model_dump(exclude_unset=True)
    if not sent:
        return json_error("no_fields", 422)
    if _bad_date(sent.get("due_date")):
        return _fail("invalid_due_date")
    fields = {k: ("" if v is None else v) for k, v in sent.items()}
    task, error = update_task(task_id, **fields)
    if error:
        return _fail(error)
    return {"task": delegated_task_brief(task), "webhook": task.get("webhook")}


@router.post("/delegated-tasks/{task_id}/complete", response_model=TaskDone)
def complete_delegated_task(task_id: DbInt, body: TaskComplete | None = None):
    """Mark a task done, store `result_notes` and log a note on the deal's timeline. Idempotent: completing a done task logs nothing more."""
    if not get_task(task_id):
        return json_error("not_found", 404)
    task, error = complete_task(task_id, result_notes=(body.result_notes if body else None) or "")
    if error:
        return _fail(error)
    return {"task": delegated_task_brief(task)}
