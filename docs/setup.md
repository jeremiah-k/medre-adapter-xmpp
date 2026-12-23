# XMPP transport setup

The XMPP adapter bridges live text between configured multi-user chat rooms
(MUC), direct peers, and other MEDRE adapters. It uses Slixmpp for TLS,
authentication, room membership, and protocol negotiation. This guide is the
adapter-owned setup reference: prerequisites, account preparation,
configuration, verification, options, and troubleshooting. Ready-made bridge
configuration templates that pair XMPP with other transports are in the
[configuration examples](../examples/README.md).

## Before you begin

- Use a dedicated XMPP account, a server with a publicly trusted TLS
  certificate, and permission to join each configured room. Account creation
  is separate from MEDRE: `medre config native` references an existing
  account and cannot provision one.
- The XMPP adapter's pinned Slixmpp requires a shared Python environment on
  Python 3.13 or later; core's minimum remains Python 3.11. If upgrading an
  existing bridge on an older interpreter, recreate the deployment environment
  with a supported interpreter and preserve the bridge configuration and
  state. See
  [installation](https://github.com/jeremiah-k/medre/blob/main/docs/ops/install.md)
  for environment management.
- Room and peer lists use exact, lowercase bare JIDs; a conversation cannot
  appear in both lists.
- Keep credentials out of shared YAML: supply the account password through
  the environment override described below.

## Set up

### Install and prepare an account

```bash
uv tool install --python 3.13 medre
medre adapters install xmpp
medre adapters
```

For a locked deployment, add the adapter to the same project as MEDRE and
use `uv run --locked medre` for the commands below. See
[installation](https://github.com/jeremiah-k/medre/blob/main/docs/ops/install.md).

`medre config native --transport xmpp --adapter-id chat --output connections.yaml`
collects the connection fields offline: the account JID, an optional password,
the optional room nickname, and optional host/port overrides. The form contacts
no server, writes a private YAML file only after the typed config validates, and
stores an entered password only in that file.

### Configure native conversations

Save a private `connections.yaml` with the connection and empty routes:

```yaml
adapters:
  xmpp:
    chat:
      jid: bridge@example.org/medre
      nickname: medre
      rooms: [bridge@conference.example.org]
      peers: [friend@example.org]
      origin_label: XMPP
routes: {}
```

Supply the password as `MEDRE_ADAPTER__CHAT__PASSWORD` through the service
manager or secret mechanism used by the deployment; an environment override
keeps precedence over a password stored in the file. Both the account's
domain and configured conversations use prepared JIDs. Room and peer lists
use exact, lowercase bare JIDs; do not include occupant nicknames or a
contact resource suffix, and never list one conversation in both `rooms` and
`peers`. Optional `host` and `port` overrides are supplied together; omit
both for DNS SRV discovery. The connection requires verified TLS and offers
no plaintext or certificate-check bypass; TLS transport encryption is
separate from end-to-end message encryption.

## Verify

A bridge needs two enabled adapter instances in one private file, so add the
second instance before building one:

- Another adapter with a native form: extend the draft into a new file that
  holds both instances, then use that file in the commands below:

  ```bash
  medre config native --transport PROVIDER --adapter-id NEW_ID \
    --config connections.yaml --output connections-2.yaml
  ```

  Replace `PROVIDER` with the second transport and `NEW_ID` with its instance
  ID; this transport again is valid, giving a second XMPP account its own
  instance.

- A hand-authored adapter without a native form: append its connection block
  to `connections.yaml`, which then holds both instances.

Confirm the installed adapters and the file holding both instances resolve,
then build and inspect the bridge (`connections-2.yaml` replaces
`connections.yaml` in the `--config` arguments after the native form):

```bash
medre adapters check --config connections.yaml
medre config bridge --config connections.yaml --output bridge.yaml
medre config check --config bridge.yaml
medre routes plan --config bridge.yaml
medre run --config bridge.yaml
```

Use `bridge@conference.example.org` or `friend@example.org` as the context,
matching the allowlist. Startup joins every configured room before
readiness. The adapter rejects destinations absent from `rooms` and `peers`
and does not infer rooms from server names; the source side of room messages
identifies the actual occupant (`room@service/nick`), and direct messages
use the contact's bare JID. Test both bridge directions from independent
accounts.

### Behavior and evidence

Text, destination-scoped native replies with readable fallback, source
attribution, opt-in negotiated typing, and bounded attachment references are
supported. Delayed history, self echoes, unsupported mutation bodies, and
bodyless controls are excluded. This live bridge does not retrieve offline
messages or room archives. OMEMO, read receipts, and puppeting are
unsupported.

A successful send confirms a local TLS transport write. A correlated
own-room echo can supply a native reply reference; it does not prove
recipient delivery.

## Options

| Key                        | Default                      | What it changes                                                    | When to touch it                                  |
| -------------------------- | ---------------------------- | ------------------------------------------------------------------ | ------------------------------------------------- |
| `jid`                      | empty                        | The account JID used to connect, with an optional resource suffix  | Always; native startup refuses an empty JID       |
| `password`                 | empty                        | The account password; sensitive                                    | Every deployment; prefer the environment override |
| `rooms`                    | empty                        | MUC bare JIDs the adapter joins and accepts inbound from           | Every bridged room; exact lowercase bare JIDs     |
| `peers`                    | empty                        | Direct-contact bare JIDs accepted inbound                          | Direct conversations; never also in `rooms`       |
| `nickname`                 | `medre`                      | MUC occupant nickname                                              | Collision in a configured room                    |
| `host`                     | DNS SRV discovery            | Explicit connection host, supplied together with `port`            | Non-SRV deployments                               |
| `port`                     | DNS SRV discovery            | Explicit connection port, supplied together with `host`            | Non-SRV deployments                               |
| `connect_timeout_seconds`  | `30.0`                       | Bound for the initial connection                                   | Slow servers                                      |
| `reconnect_delay_seconds`  | `5.0`                        | Base delay between reconnect attempts                              | Server-directed reconnect pacing                  |
| `max_text_bytes`           | `16384`                      | UTF-8 byte budget for rendered outbound text                       | Server message-size limits                        |
| `inbound_queue_size`       | `100`                        | Adapter-local inbound queue capacity                               | Bursty rooms                                      |
| `origin_label`             | empty                        | Prefix identifying this origin on the other side                   | Labeling in mixed bridges                         |
| `relay_prefix`             | unset (composed attribution) | Custom rendering template for relayed text                         | Custom presentation                               |
| `metadata_embedding`       | `true`                       | Whether MEDRE metadata is embedded in outbound messages            | Presentation changes                              |
| `allowed_attachment_hosts` | empty (public hosts only)    | Exact lowercase hosts that may serve inbound attachment references | Self-hosted upload services on private ranges     |

The `relay_prefix` default (`None`) does not disable attribution: the
renderer composes the origin-code prefix `[origin-code] sender/origin-label: `
for messages relayed from another transport (the origin code names the
source transport, and the `/origin-label` segment is omitted when no label
resolved) and `sender: ` for same-transport or unknown sources. An explicit
empty string suppresses the prefix, and a custom template replaces the
composed default using the shared attribution placeholders (for example
`{sender}`, `{origin_label}`).

## Troubleshooting

The adapter reconnects and rejoins after a transport outage; authentication
rejection needs operator action. If a room or contact does not bridge, check
that its exact lowercase bare JID appears in exactly one of `rooms` or
`peers`, and that the account has permission to join the room.

## Reference

- The core [transport profile](https://github.com/jeremiah-k/medre/blob/main/docs/spec/transport-profiles/xmpp.md) and this adapter's
  [configuration schema](schemas/config.schema.json) and
  [native metadata schema](schemas/native.schema.json) publish the full
  contract.
- [Guided configuration](https://github.com/jeremiah-k/medre/blob/main/docs/ops/guided-configuration.md) — the route builder used to connect
  two adapters.
- The [adapter contract](spec/adapter.md) defines behavior, and the
  [protocol design](protocol-design.md) explains the standards and seams for
  the extensions this adapter does not implement.
