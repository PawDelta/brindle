"""Launches, receipts and weekly digest contract.

Launches the person makes (brindle.media.made_launches): GET /launches returns
{launches}, each with its posts and emails. POST /launches takes {name,
launchAt, about, pageUrl?, hold, holdUntil?, networks?, offerId?} and returns
the launch; GET/PUT /launches/{id} read or change it (PUT takes revision and
any fields, plus keepLines to move without flagging). POST
/launches/{id}/move-preview {launchAt} says what a move would move and flag;
/end {revision, choice: drafts|discard}; /live (the page is up);
/posts/{post}/approve and /send-now take an optional revision, and /move takes
{at}. POST /launches/tell
{sentence} reads a sentence back (a metered model action) without changing
anything. POST /launch-offers/{id} {decision: dismissed} answers Today's offer.

GET /launches/held returns the source launches (embargoed posts), with the
source ID as each entry's id. POST
/launches/{id}/check or /release returns the refreshed entry. Use source
rules/events for the release condition and the queue for eligible drafts.
POST /launches/{id}/slots saves a composition using the Calendar draft body
and associates its slots with the launch. Calendar edits keep the association.

GET /results returns receipts for the current UTC week and a digest with
week, read and decision (or null). The optional ISO Monday `week` selects
the digest week, defaulting to the previous week. Use queue deliveries for
receipt identity and state, metrics.read for live stats and digest.build for
weekly figures. Include dry-run receipts with draftId and dryRun, without
fabricating links or stats. PUT /results/receipts/{id}/reconciliation
takes answer and optional link and returns SendOutcome. Reconcile only an
uncertain delivery. An explicit missing answer may make the existing queue
entry eligible again under its pacing policy.
PUT /results/digest/{week} updates read and/or decision and returns the
saved read/decision. Off-state reads avoid SQLite and writes are refused.
"""

from functools import wraps

from starlette.routing import Route

from brindle.daemon.routes_media_support import media_endpoint
from brindle.media import calendar, made_launches
from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.service.dto import MediaLaunchPostActionDTO
from brindle.service.errors import ServiceError


def launch_endpoint(handler):
    @wraps(handler)
    def action(store, clock, params, body):
        try:
            return handler(store, clock, params, body)
        except PermissionError as exc:
            raise ServiceError("conflict", str(exc), 409) from None
        except LookupError:
            raise ServiceError("not_found", "No such launch or result", 404) from None
        except ValueError as exc:
            raise ServiceError("invalid", str(exc)) from None
    return media_endpoint(action)


def get_held_launches(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.launch_data(clock)


# Launches the person makes (made_launches). The reader is swapped for a fake in tests.
READER: made_launches.LaunchReader = made_launches.ModelLaunchReader()


def get_launches(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return made_launches.list_all(store, clock)


def post_launch(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    from brindle.daemon import routes_media_email

    return made_launches.create(store, body, clock, email_writer=routes_media_email._writer(store))


def get_launch(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return made_launches.get(store, params["id"], clock)


def put_launch(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    from brindle.daemon import routes_media_email

    return made_launches.update(store, params["id"], body, clock, email_writer=routes_media_email._writer(store))


def post_move_preview(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return made_launches.preview_move(store, params["id"], body, clock)


def post_end(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return made_launches.end(store, params["id"], body, clock)


def post_page_live(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return made_launches.page_live(store, params["id"], clock)


def post_approve(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    action = MediaLaunchPostActionDTO.model_validate(body)
    return made_launches.approve(store, params["id"], params["post"], clock, revision=action.revision)


def post_send_now(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    action = MediaLaunchPostActionDTO.model_validate(body)
    return made_launches.send_now(store, params["id"], params["post"], clock, revision=action.revision)


def post_move_post(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return made_launches.move_post(store, params["id"], params["post"], body, clock)


def post_tell(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return made_launches.tell(store, body, clock, READER)


def post_offer(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return made_launches.decide_offer(store, params["id"], body, clock)


def post_launch_check(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.launch_check(params["id"], clock)


def post_launch_release(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.launch_release(params["id"], clock)


def post_launch_slot(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return calendar.save(store, None, body, clock, launch_id=params["id"])


def get_results(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.results_data(params.get("week"), clock, delivery_id=params.get("delivery"))


def put_reconciliation(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.results_reconcile(params["id"], body, clock)


def put_digest_state(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.results_save_digest_state(params["week"], body, clock)


ROUTES = [
    Route("/v1/media/launches", launch_endpoint(get_launches), methods=["GET"]),
    Route("/v1/media/launches", launch_endpoint(post_launch), methods=["POST"]),
    Route("/v1/media/launches/tell", launch_endpoint(post_tell), methods=["POST"]),
    Route("/v1/media/launches/held", launch_endpoint(get_held_launches), methods=["GET"]),
    Route("/v1/media/launches/{id}", launch_endpoint(get_launch), methods=["GET"]),
    Route("/v1/media/launches/{id}", launch_endpoint(put_launch), methods=["PUT"]),
    Route("/v1/media/launches/{id}/move-preview", launch_endpoint(post_move_preview), methods=["POST"]),
    Route("/v1/media/launches/{id}/end", launch_endpoint(post_end), methods=["POST"]),
    Route("/v1/media/launches/{id}/live", launch_endpoint(post_page_live), methods=["POST"]),
    Route("/v1/media/launches/{id}/posts/{post}/approve", launch_endpoint(post_approve), methods=["POST"]),
    Route("/v1/media/launches/{id}/posts/{post}/send-now", launch_endpoint(post_send_now), methods=["POST"]),
    Route("/v1/media/launches/{id}/posts/{post}/move", launch_endpoint(post_move_post), methods=["POST"]),
    Route("/v1/media/launch-offers/{id}", launch_endpoint(post_offer), methods=["POST"]),
    Route("/v1/media/launches/{id}/check", launch_endpoint(post_launch_check), methods=["POST"]),
    Route("/v1/media/launches/{id}/release", launch_endpoint(post_launch_release), methods=["POST"]),
    Route("/v1/media/launches/{id}/slots", launch_endpoint(post_launch_slot), methods=["POST"]),
    Route("/v1/media/results", launch_endpoint(get_results), methods=["GET"]),
    Route("/v1/media/results/receipts/{id}/reconciliation", launch_endpoint(put_reconciliation), methods=["PUT"]),
    Route("/v1/media/results/digest/{week}", launch_endpoint(put_digest_state), methods=["PUT"]),
]
