# XMPP text adapter contract

## Conversations and identities

MEDRE routes use exact bare JIDs. Configured `rooms` identify XEP-0045 MUC
rooms; configured `peers` identify direct contacts. The lists MUST be disjoint.
The adapter MUST NOT infer a room from a hostname prefix or send to an
unconfigured destination. Configured identifiers MUST match Slixmpp's RFC 7622
prepared representation at native startup; preparation MUST NOT silently alter
a routed recipient.

A room message's source identity is its occupant JID (`room@service/nickname`).
Its conversation is the room's bare JID. A direct message's source identity and
conversation are the sender's bare JID, retaining the same context across
resource changes. Nicknames MUST NOT be promoted to account identities. An
XEP-0421 `occupant-id` supplied by the room is recorded in the native namespace
as the only stable sender anchor in anonymous MUCs; ambiguous, empty or
malformed elements are omitted rather than guessed, and a recorded occupant ID
MUST NOT replace the occupant JID or grant identity, relation, or delivery
authority.

The codec MUST derive repeatable canonical IDs from the adapter, conversation,
sender and an available message ID. In a MUC, a room-issued XEP-0359
`stanza-id` with `by` equal to the configured bare room JID takes precedence
only after that room advertises `urn:xmpp:sid:0` through XEP-0030 discovery.
Discovery evidence MUST travel with the received stanza through queued admission
and MUST NOT be borrowed from a replacement connection. Verified IDs are scoped
to their assigning room; client IDs are scoped to the full sending JID. Bare-JID
conversation identity MUST NOT collapse independent resource message IDs.
A verified room ID takes precedence
for the native reference, enabling XEP-0461 replies to address that room ID.
The sender-provided `id` remains recorded separately for diagnostics and
canonical deduplication but MUST NOT be registered as a MUC reply native
reference when the room-issued ID is absent. Direct chats continue using the
client `id`. Unknown `by` authorities MUST NOT override the reference. Neither identifier proves
authorship, recipient delivery, or global identity. Independent arrivals
without IDs receive distinct canonical IDs.

## Inbound admission

Only configured live plain-text conversations are admitted. The codec MUST
ignore empty bodies, protocol controls without bodies, self echoes, unknown
senders, unsupported message types, oversized text, nested markup in a plain
body, and both XEP-0203 and legacy delayed history. MUC joins MUST request zero
history. This live bridge does not provide offline backlog recovery or MAM
checkpoints; delayed direct messages are deliberately excluded as well.

Correction, retraction, fastening and reaction stanzas MUST NOT be reinterpreted
as fresh text merely because they carry a compatibility body. The adapter
recognizes the exact message-level markers below and drops the stanza before
body admission, in both direct and MUC conversations:

- XEP-0308 correction: `replace` in `urn:xmpp:message-correct:0`.
- XEP-0424 retraction (both namespace versions): `retract` and `retracted` in
  `urn:xmpp:message-retract:0` and `urn:xmpp:message-retract:1`, including
  tombstones carrying XEP-0425 `urn:xmpp:message-moderate:1` moderation metadata.
  A retraction is an unenforceable display request, not proof of secure deletion
  or removal from recipients.
- XEP-0422 fastening: `apply-to` in `urn:xmpp:fasten:0`.
- XEP-0444 reactions: `reactions` in `urn:xmpp:reactions:0`, whether a reaction
  set or an empty removal.

These stanzas produce no canonical event, relation, or text fallback, and none
of their features is advertised through service discovery. The pinned Slixmpp
plugins for these XEPs MUST NOT be registered: registration advertises support.
Their capabilities remain `unsupported`; promotion requires an owner capability
decision, core profile changes, per-destination feature discovery, mutation
target ownership (core `bound_owned` for edits and deletes), and live
qualification. Reaction updates are replacement sets, not independent additions,
and XEP-0422 is Deferred while XEP-0444 is Experimental.

XEP-0461 reply references MAY become canonical reply relations without
inventing target-event identity or mutation ownership. Outbound native replies
MUST use a reference bound to the exact destination adapter and conversation.
Unknown, contradictory or incompatible bindings MUST retain readable text
fallback. A reply MUST NOT be represented as a full threaded conversation.
Direct message references MUST prefer an unambiguous XEP-0359 origin ID over a
server-rewritten stanza ID.

The session MUST bound pending inbound work and report queue overflow and
admission failures through counters and logs. It MUST NOT acknowledge durable
admission, advance an archive cursor, or emit delivery receipts on overflow.
The runtime remains authoritative for admission and persistence.

Supplied native facts are recorded, not discarded. Each admitted event carries
the receiving stream's negotiated TLS state on the canonical transport metadata
(`transport_encrypted`), read from the SDK's negotiated socket at receipt time;
it MUST NOT be presented as end-to-end encryption or bridge confidentiality. A
bounded opted-in `public_facts` projection — the stanza `message_type` and
whether the room-issued stanza-ID trust outcome applied — is the single source
of xmpp facts for core's transport-neutral bridge context; arbitrary native
data MUST NOT cross that boundary.

## Rendering and handoff

Rendering MUST remain separate from delivery. The renderer uses core's shared
source projection, attribution formatter and relation fallback. It MUST preserve
explicit empty origin labels, validate the final text budget after attribution,
and reject oversized output rather than silently truncating it. Slixmpp MUST
serialize XML; body content is plain text even when it contains markup-like
characters. XEP-0461 replies MAY include an XEP-0428 quote fallback, bounded by
the final text budget. The user message MUST NOT be clipped to fit a quote.
Incoming supported fallback ranges MUST use Unicode code-point offsets, preserve
quoted context separately from the answer, and ignore malformed ranges without
removing message text. Fallback-only bodies MUST NOT become fresh messages.
XHTML-IM (XEP-0071) is deprecated and MUST NOT be parsed, rendered, or used as
an ingress source. A `http://jabber.org/protocol/xhtml-im` `html` element and
its `http://www.w3.org/1999/xhtml` body are ignored: when a plain
`jabber:client` body is present it is the sole text source, and XHTML markup
never becomes formatting, links, or media; a stanza carrying only XHTML-IM and
no plain body is not admitted. Outbound XMPP carries a plain body plus optional
XEP-0393 directives only and never emits or advertises XHTML-IM. Markdown,
source impersonation and puppeting are not performed.

Native delivery MUST validate the target adapter, configured destination,
message type, body and budget before writing. A successful handoff means XML
was passed to the local TLS transport during the call. It MUST report
`confirmation_level: local_transport`; local SDK queue admission, server
acceptance, recipient delivery and read state MUST NOT be conflated. The
provider registers no outgoing stanza transformations or stream-management
plugin and uses the SDK's immediate `send_raw` transport seam after SDK stanza
serialization. Any future encryption or stream-management support MUST revisit
this handoff contract rather than bypass its filters.

For MUC sends, the adapter MUST NOT expose its client-generated message ID as
though the room had assigned it. It MAY await a matching own echo for at most
five seconds, with at most 128 pending correlations per connection. Correlation
requires the configured occupant, an unchanged origin ID and body, no delayed
history, and one unambiguous stanza ID assigned by a room advertising XEP-0359.
Direct sends use their own origin-ID namespace. Missing, conflicting, timed-out
or disconnected echo evidence MUST leave the native reference absent; after a
successful transport write, missing correlation alone MUST NOT trigger a failed
handoff or retry. Cancellation and connection shutdown MUST release pending
correlation ownership. Room echoes MUST remain excluded from canonical ingress.
A correlated room echo does not establish recipient delivery or read state.

The configured `max_text_bytes` budget MUST be reported consistently to core
planning and health checks for real and fake adapter instances.

## Attachment carriage

Attachments ride bounded HTTP(S) transfers only; the runtime attachment seam
owns enablement, the byte budget, the transfer permit and the deadline.
Inbound media is exactly one XEP-0066 out-of-band reference on an admitted
conversation. The codec drops the attachment stanza's own caption body — the
reference alone decides the event — and the bytes fetch under the seam budgets
with the configured `allowed_attachment_hosts`, re-checking the host at every
redirect hop and refusing forbidden network ranges. A refused or failed
transfer admits the matching unavailable descriptor (`policy_disabled`,
`oversized`, `fetch_exhausted`) instead of inventing bytes or blocking the
ingress queue on the source's behalf. Outbound rendering accepts only
retained descriptors, and the wire URL exists only after the XEP-0363 HTTP
upload completes inside delivery: a file message carries no caption or reply
markup, the referenced URL is the only XMPP-visible handle, and server storage
limits stay outside MEDRE's transfer budgets. Recipient retrieval of an
uploaded file stays unconfirmed; attachment delivery evidence remains
`local_transport`.

## Connection lifecycle

Native startup MUST require credentials, verified TLS, and successful joins of
all configured rooms before readiness. Plaintext fallback and certificate
verification overrides are not configuration options. TLS protects the client
connection; the adapter makes no end-to-end encryption claim. The negotiated
TLS state is observed from the SDK's socket rather than re-negotiated, and a
non-TLS observation MUST be recorded honestly as an unencrypted transport
instead of being assumed away.

Slixmpp owns DNS SRV discovery, authentication, stanza parsing and MUC protocol
handling. A host override MUST supply its port as well. The session owns bounded
startup time, a bounded ingress queue, and lifetime reconnection with a positive
retry delay. Each replacement connection authenticates and rejoins rooms.
Exhaustion of all SASL authentication mechanisms MUST stop retries; a single mechanism failure MAY precede a successful fallback. Unexpected MUC occupant identity is a permanent configuration failure, not a reconnect condition. Room self-unavailability MUST
invalidate readiness. Shutdown MUST cancel connection attempts, join handlers,
keepalive schedules, the SDK filter worker, the reconnect task and ingress
worker. Queued work is not durable and MUST NOT survive a session restart.

### In-process session ownership states

The SDK session MUST distinguish `NEW`, `STARTING`, `ACTIVE`, `STOPPING`,
`STOPPED`, and `ABANDONED`. Health strings remain a separate observation of
native connectivity. `STARTING` and `ACTIVE` alone permit inbound acceptance.
A new start MAY follow a completely retired `STOPPED` session, but concurrent
starts and any start while an earlier task remains active MUST be refused.

Stop MUST wait at most its configured finite, nonnegative budget for owned
workers to honor cancellation. Failure to retire them MUST leave their task
references owned and the session `ABANDONED` with failed health. The session
MUST reject outbound and inbound work and MUST NOT report a late `healthy`
state in that condition. A subsequent stop MAY retry retirement, but native
callbacks that ignore cancellation cannot be forcibly preempted by asyncio.
An `ABANDONED` session MUST NOT restart until retirement has completed.
The adapter MUST retain the failed-to-stop session object so a subsequent stop
can retry cleanup; detaching that owner on failure is prohibited. The same
shutdown deadline MUST cover waiting for another cleanup caller and retiring
native work. Invalid budgets MUST be rejected before changing health observation.
A failed or interrupted native close MUST retain its connection owner and MUST
NOT authorize reconnect or reuse; a subsequent stop MAY retry native cleanup.
Unexpected runner cancellation MUST enter `ABANDONED` and reject fresh
native ingress until explicit cleanup retires its owners. Startup cancellation
MUST propagate even if cleanup fails. Once stopping begins,
remaining queued stanzas and unstarted typing-batch entries MUST NOT be admitted;
a callback already in progress retains its existing ownership until it settles.

## Optional protocol features

XEP-0085 defines chat state notifications, including typing. Those events are
ephemeral and MUST NOT be encoded as chat messages or durable delivery lifecycle
events. The adapter MUST declare the typing capability and use MEDRE's optional
source-bound activity sink only when the route explicitly opts in. Live
configured composing states create finite actor leases; active, paused and
inactive release the actor. Direct gone releases activity; groupchat gone MUST
be ignored. Delayed, threaded, self, ambiguous and unconfigured notifications
MUST NOT grant activity. Replacement connections MUST NOT inherit chat-state
negotiation or outgoing state.

Bodyless states MUST use an independently bounded coalescing mailbox rather
than consume ordinary message-ingress capacity. Outgoing state uses the relay
identity. Direct peers MUST first demonstrate chat-state support through a live
valid state; MUC sends follow XEP-0085 groupchat rules. Identical standalone
composing notifications MUST NOT repeat. Content sent during a tracked session
MUST include active so subsequent composing represents a valid transition.

XMPP has no Matrix-style server-managed composing timeout. A lost stop or a
long uninterrupted composition can differ from the host's 30-second freshness
projection. Local writes MUST NOT be presented as receipt-backed delivery.
State caches are bounded to 256 conversations per connection; if all entries
are composing, another conversation's state is refused until an entry becomes
inactive. Shutdown is best effort and MUST NOT persist activity.

XEP-0184 delivery receipts and XEP-0333 displayed markers are distinct from
MEDRE's local handoff receipts. Their implementation requires attempt/native-ID
correlation and truthful evidence levels. Neither is advertised here. Presence,
message mutations, MAM, OMEMO, rich text and puppeting likewise remain
unadvertised. Capability declarations describe implemented adapter
behavior, not everything available in the XMPP ecosystem.

## Message styling

Inbound presentation MUST follow [XEP-0393](https://xmpp.org/extensions/xep-0393.html).
The codec MUST parse blocks before inline spans, keep code opaque, retain literal
directives in the plain body, and use original Unicode code-point offsets.
Nested quote levels sharing the same original range MAY share one semantic span.
The `urn:xmpp:styling:0` unstyled control MUST suppress presentation parsing.
Reply fallback removal MUST precede span calculation. Parsing MUST bound body
size, span count, and nesting; unsupported metadata MUST leave plain text intact.

Outbound semantic inline styles MAY use XEP-0393 directives only when parsing the
complete result reproduces the intended spans. Native directives MUST NOT be
duplicated. Unsupported links/blocks, conflicting delimiter boundaries,
unintended prefix styling, or formatting overhead beyond the destination budget
MUST retain the plain body and emit an unstyled control. Directives MUST NOT be
inserted invisibly or interpreted through Markdown. Native block directives MAY
be retained when already represented by the canonical body. Added reply quotes
MUST NOT introduce unintended source styles. The adapter MUST advertise
`urn:xmpp:styling:0` through service discovery and serialize the unstyled control
as a separate XML element, never as body markup.

## Structured relay context

With `metadata_embedding=true` (the default), rendered messages MUST carry valid
bounded core v1 source claims independently of the visible prefix. The native
connection MUST encode them in a `context` extension qualified by
`urn:medre:bridge-context:1`, using XMPP's namespaced extended-content model
([RFC 6120 section 8.4](https://xmpp.org/rfcs/rfc6120.html#stanzas-extended)).
This is a MEDRE extension, not a standardized sender-impersonation mechanism.

The extension has `schema_version="1"`, one `source` element and one `relations`
element. Known scalar fields are attributes. An absent optional value is omitted;
an explicit empty string is retained. Scoped references use `native_ref` and
`target_native_ref` children; relation hints use `relation` children. Every child
uses the same namespace. The shared core bridge-context schema defines allowed
fields and per-field bounds. Both internal serialized context and emitted XML
MUST fit 16 KiB; XML escaping counts. Unrepresentable optional context MUST be
omitted without altering the visible message. Metadata embedding MAY be disabled.

Inbound context MUST be bounded and normalized, and malformed, duplicate or
unsupported context MUST be ignored without discarding valid text. Unknown fields
MUST be discarded. Valid context remains a remote relay claim under
`metadata.native.data.xmpp.relay.bridge_context`; it MUST NOT replace the actual
sender, canonical event ID, source native reference or native reply relation.
Native stanza IDs and exact scoped reply binding keep their existing authority.

Text-only fallback MUST omit structured relation hints. Private SDK data MUST NOT
be copied into the extension. Ordinary clients continue to show the bridge's
native identity and the readable attribution prefix; no per-message nick changes
or invented sender accounts are performed.

## Native health notifications

The provider MUST use the same retained native state for health probes and the
optional `AdapterContext.report_health` sink. Reports MUST describe settled
`healthy`, `degraded` or `failed` observations for the bound adapter. Startup and
stop MUST delimit the reporting lifetime; retired callbacks MUST NOT publish
for a replacement. Observer exceptions MUST NOT interrupt native operations,
release ownership, create receipts or authorize another send. Contexts without
the sink retain explicit-probe compatibility.

Authentication and configured room joins establish healthy native session state.
Connection loss and reconnect backoff MUST report degraded health. Permanent
native refusal and unexpected sync-owner cancellation MUST report failed health.
Health does not prove recipient delivery or reading.

The cancellation fence MUST include native connection cleanup and reconnect
backoff. Unexpected runner cancellation in either phase MUST report failed
health; shutdown-owned cancellation MUST retain the retired callback fence.

## Stopped-state declaration

The adapter ships a provider-owned stopped-state declaration referenced from
its `AdapterSpec` through the optional `stopped_state_declaration` symbol. The
declaration MUST NOT import the transport SDK, MUST NOT open a session, and
MUST resolve everything from configured values alone. Configured instances
MUST be declared `stateless_local` with zero files: the account credential
lives in configuration or an environment override and is never part of a
state snapshot. The adapter owns no local ownership primitive; local
exclusion MUST be reported as unsupported because another host holding the
same JID is arbitrated by the server, not by a machine-local lock. Consumers
and selection enforcement live in `medre.maintenance.stopped_declare` on the
core side.

## Common diagnostic projection

Native and SDK-free adapters MUST expose the core common diagnostic keys.
`health` MUST match the same retained observation returned by `health_check`;
`mode` MUST distinguish `live` from `fake`. Legacy provider-specific keys MUST
remain available. Unobserved connection state, uncounted delivery failures,
and unavailable reconnect/error details MUST remain `None`, rather than
fabricated success, zero counts or inferred remote reachability. Cumulative
`reconnects` MUST NOT be relabeled as consecutive `reconnect_attempts`.

Source-owned public native facts may be carried within the same MEDRE context
extension as a `<native_facts namespace="SOURCE">` child of `<source>`.
The child's character data contains a compact JSON mapping of at most twelve
bounded scalar fields, with ordinary XML escaping and the existing 16 KiB wire
budget. These are untrusted remote hints, never stanza-origin or relation proof.

Optional relay context MUST be representable within the UTF-8 durable payload
and serialized XML budgets. Invalid Unicode claims, including lone surrogates
escaped inside JSON public facts, MUST be omitted without dropping native text.

Offline rendering and preview MUST NOT import an installed transport SDK to
size optional context. After native startup loads the SDK serializer, its wire
size remains authoritative for context validation before sending.

When rendering supplied source attribution, origin-label precedence MUST be the
explicit route/context label, then the attribution snapshot label, then the
configured source label. Only `None` falls through; an explicit empty label
MUST be preserved at each level.
