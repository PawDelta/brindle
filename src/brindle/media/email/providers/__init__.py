"""The email tools Media can send through. ``REGISTRY`` is the one list: the app's Accounts screen, the daemon routes
and the draft flow all read it, so a provider added here shows up everywhere with no other change.

How to add a provider
---------------------
1. Write ``providers/<name>.py``: a subclass of ``EmailProvider`` (see ``base.py``). Set ``info`` (key, display name,
   icon key, one plain setup line), ``capabilities`` (``can_schedule``, ``segments``, ``stats``, ``auth``) and
   ``unsubscribe_html`` (the footer the tool requires, in its own merge syntax). Fill in ``host_ok`` (the tool's own API
   hosts, or the configured Admin host for a self-hosted provider), ``_base_url``, ``_headers`` (the authorization
   header, from the credentials), ``_list_audiences``, ``_create_campaign`` (make a draft: Media writes it down
   before uploading content where the API permits separate calls), ``_upload_content`` (put the content into a
   campaign that exists, as often as asked; a failure carries the campaign as ``ref``),
   ``_discard`` (delete or archive a campaign that has not gone out),
   ``_read_status`` (draft, scheduled, sending, sent, cancelled or stopped; ``cancelled`` is a schedule taken back
   before anything went out, ``stopped`` a send cancelled part way, and a send still being cancelled is ``sending``:
   Media never sends again to everyone after a stop), ``_send_now``, and, when the tool can, ``_schedule`` (a time that
   cannot be kept must fail: Media never sends right away in its place) and ``_read_stats``. Call the tool only through
   ``self._call``: it checks the host, maps every failure to a ``ProviderError`` and never puts a header, a body or the
   key in a message. The base class already handles dry run, capability refusals, previews, and the check that a
   campaign id is only used through the account that made it, so do not repeat them.
2. Add the class to ``REGISTRY`` below.
3. The Accounts grid is drawn from this list, and shows the tool's first letter as its mark. Set ``requires_url``
   when the provider needs an installation or data center URL along with the key.
4. Test it with the shared helper: ``tests/media/email_contract.py``. Give ``run_contract`` a handler that answers the
   tool's calls with its documented JSON, and add one or two tests for what is special (an odd id, a rounding rule).
   Quote the tool's documentation page in the module docstring, and list anything you could not confirm there.
5. OAuth tools: set ``auth=AuthKind.OAUTH``, implement ``authorize_url`` and ``exchange_code``, and the Connect button
   appears. The daemon's ``/v1/media/email/providers/{id}/oauth/start`` route answers 501 until a provider supports it.

Credentials are stored like the social accounts' (the keystore, never the database and never a log). Dry run is the
default for every new connection until the person turns on live sending for it.
"""

from __future__ import annotations

from brindle.media.email.providers.activecampaign import ActiveCampaignProvider
from brindle.media.email.providers.base import EmailProvider
from brindle.media.email.providers.beehiiv import BeehiivProvider
from brindle.media.email.providers.brevo import BrevoProvider
from brindle.media.email.providers.buttondown import ButtondownProvider
from brindle.media.email.providers.customerio import CustomerIOProvider
from brindle.media.email.providers.dotdigital import DotdigitalProvider
from brindle.media.email.providers.elasticemail import ElasticEmailProvider
from brindle.media.email.providers.getresponse import GetResponseProvider
from brindle.media.email.providers.ghost import GhostProvider
from brindle.media.email.providers.hubspot import HubSpotProvider
from brindle.media.email.providers.iterable import IterableProvider
from brindle.media.email.providers.klaviyo import KlaviyoProvider
from brindle.media.email.providers.listmonk import ListmonkProvider
from brindle.media.email.providers.mailchimp import MailchimpProvider
from brindle.media.email.providers.mailerlite import MailerLiteProvider
from brindle.media.email.providers.mailjet import MailjetProvider
from brindle.media.email.providers.mautic import MauticProvider
from brindle.media.email.providers.moosend import MoosendProvider
from brindle.media.email.providers.omnisend import OmnisendProvider
from brindle.media.email.providers.sendgrid import SendGridProvider

REGISTRY: dict[str, type[EmailProvider]] = {
    MailchimpProvider.info.key: MailchimpProvider,
    KlaviyoProvider.info.key: KlaviyoProvider,
    BeehiivProvider.info.key: BeehiivProvider,
    GhostProvider.info.key: GhostProvider,
    ButtondownProvider.info.key: ButtondownProvider,
    GetResponseProvider.info.key: GetResponseProvider,
    OmnisendProvider.info.key: OmnisendProvider,
    CustomerIOProvider.info.key: CustomerIOProvider,
    SendGridProvider.info.key: SendGridProvider,
    MailjetProvider.info.key: MailjetProvider,
    ElasticEmailProvider.info.key: ElasticEmailProvider,
    MoosendProvider.info.key: MoosendProvider,
    HubSpotProvider.info.key: HubSpotProvider,
    BrevoProvider.info.key: BrevoProvider,
    ActiveCampaignProvider.info.key: ActiveCampaignProvider,
    MailerLiteProvider.info.key: MailerLiteProvider,
    ListmonkProvider.info.key: ListmonkProvider,
    MauticProvider.info.key: MauticProvider,
    IterableProvider.info.key: IterableProvider,
    DotdigitalProvider.info.key: DotdigitalProvider,
}


def provider_class(key: str) -> type[EmailProvider] | None:
    return REGISTRY.get(key)


def registry_listing() -> list[dict]:
    """What the app's Accounts screen draws its grid from."""
    return [{
        "key": cls.info.key, "name": cls.info.name, "icon": cls.info.icon, "setupHelp": cls.info.setup_help,
        "keyLabel": cls.info.key_label, "auth": cls.capabilities.auth.value,
        "requiresUrl": cls.info.requires_url,
        "urlLabel": cls.info.url_label if cls.info.requires_url else None,
        "canSchedule": cls.capabilities.can_schedule, "segments": cls.capabilities.segments,
        "stats": cls.capabilities.stats,
        **({"publishingRequirement": cls.capabilities.publishing_requirement}
           if cls.capabilities.publishing_requirement else {}),
    } for cls in REGISTRY.values()]
