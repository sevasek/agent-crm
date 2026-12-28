"""Who is behind the change being made now: the signed-in user, an API key, or the system.

`services/activities.py` stamps this on every activity it writes, so no
function in between has to pass it along.

- Each HTTP request runs inside `request_actor()` (a middleware in
  app/main.py), which starts with nobody. The two places that check a
  credential, `get_current_user` and the `/api/v1` key check, call `identify()`.
- Outside a request (cron, imports, scripts) the actor is the system.
- `as_system()` marks work the app does by itself during a request, such as a
  stage automation, and keeps the name of whoever set it off.

The context variable holds one object per request. Starlette copies the
context, not the object, into its child tasks and worker threads, so an
`identify()` in one of them is seen by the whole request and by no other.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

USER, AGENT, SYSTEM = "user", "agent", "system"


@dataclass
class Actor:
    type: str | None = None  # None: a request that has not been identified
    id: int | None = None  # users.id or api_keys.id
    name: str | None = None
    set_off_by: str | None = None  # name of the user or key behind the system's work


_current = ContextVar("actor", default=Actor(SYSTEM))


def current_actor() -> Actor:
    return _current.get()


@contextmanager
def _acting_as(actor):
    token = _current.set(actor)
    try:
        yield
    finally:
        _current.reset(token)


def request_actor():
    """Wrap one request. Nothing is inherited from the context it started in."""
    return _acting_as(Actor())


def identify(actor_type: str, actor_id: int, name: str) -> None:
    """Say who this request is from, once its credential has been checked.
    Does nothing outside a request, or when the request is already identified."""
    actor = _current.get()
    if actor.type is None:
        actor.type, actor.id, actor.name = actor_type, actor_id, name


@contextmanager
def as_system():
    """The app's own work. Also a decorator: `@as_system()`."""
    actor = _current.get()
    with _acting_as(Actor(SYSTEM, set_off_by=actor.set_off_by or actor.name)):
        yield
