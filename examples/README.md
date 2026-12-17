# Configuration examples

Ready-made bridge configuration templates for the XMPP adapter. Each file is
a complete runtime configuration pairing XMPP with one or more other MEDRE
adapters, including a bidirectional route between every adapter pair.

The templates use placeholder JIDs, rooms, channels, and peer identifiers.
Replace them with your own values before running, and keep credentials out of
these files: supply the account password through the environment override
described in the [XMPP setup guide](../docs/setup.md). The
[adapter README](../README.md) covers installation and general
configuration. Partner transports document their own credential setup and
channel rules in their adapter repositories, listed at the bottom of this
page.

## Choosing an example

Start from a two-adapter pairing and grow only when you need more. The mesh
and off-grid pairings reach radios and nearby devices without internet
infrastructure; the chat platform pairings connect XMPP to networks you may
already run; the multi-adapter files show several transports sharing one
runtime and serve mainly as references for the route shape.

The Matrix pairing sets `encryption_mode: plaintext` for simplicity. For
encrypted Matrix rooms, set `encryption_mode: e2ee_required` and follow the
E2EE identity setup in the
[Matrix adapter guide](https://github.com/jeremiah-k/medre-adapter-matrix/blob/main/docs/setup.md)
instead. The Bitchat pairings run through a temporary LitChat 0.2.0 headless
backend on a Linux host with BlueZ while native support is developed; see the
[Bitchat adapter](https://github.com/jeremiah-k/medre-adapter-bitchat) before
depending on them unattended.

## One-to-one mesh and off-grid pairings

| Example                                      | Adapters          | Purpose                                                                         |
| -------------------------------------------- | ----------------- | ------------------------------------------------------------------------------- |
| [meshtastic-xmpp.yaml](meshtastic-xmpp.yaml) | Meshtastic ↔ XMPP | Relay between a Meshtastic radio channel and an XMPP multi-user chat room       |
| [meshcore-xmpp.yaml](meshcore-xmpp.yaml)     | MeshCore ↔ XMPP   | Relay between a MeshCore radio channel and an XMPP multi-user chat room         |
| [bitchat-xmpp.yaml](bitchat-xmpp.yaml)       | Bitchat ↔ XMPP    | Relay between Bitchat's public `#mesh` channel and an XMPP multi-user chat room |
| [lxmf-xmpp.yaml](lxmf-xmpp.yaml)             | LXMF ↔ XMPP       | Relay between an LXMF peer identity and an XMPP multi-user chat room            |

## Chat platform pairings

| Example                                        | Adapters            | Purpose                                                                                                                                         |
| ---------------------------------------------- | ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| [matrix-xmpp.yaml](matrix-xmpp.yaml)           | Matrix ↔ XMPP       | Relay between a Matrix room and an XMPP multi-user chat room                                                                                    |
| [xmpp-simplexchat.yaml](xmpp-simplexchat.yaml) | XMPP ↔ SimpleX Chat | Relay between an XMPP multi-user chat room and a SimpleX Chat group; raises the runtime adapter start timeout for SimpleX Chat's native startup |

## Multi-adapter reference configurations

| Example                                                                                      | Adapters                                        | Purpose                                                |
| -------------------------------------------------------------------------------------------- | ----------------------------------------------- | ------------------------------------------------------ |
| [meshtastic-meshcore-xmpp.yaml](meshtastic-meshcore-xmpp.yaml)                               | Meshtastic + MeshCore + XMPP                    | Two radio meshes sharing one XMPP room                 |
| [meshtastic-meshcore-bitchat-xmpp.yaml](meshtastic-meshcore-bitchat-xmpp.yaml)               | Meshtastic + MeshCore + Bitchat + XMPP          | Three radio sources around one XMPP room               |
| [matrix-meshtastic-meshcore-bitchat-xmpp.yaml](matrix-meshtastic-meshcore-bitchat-xmpp.yaml) | Matrix + Meshtastic + MeshCore + Bitchat + XMPP | One Matrix room alongside two radio meshes and Bitchat |
| [meshtastic-meshcore-bitchat-lxmf-xmpp.yaml](meshtastic-meshcore-bitchat-lxmf-xmpp.yaml)     | Meshtastic + MeshCore + Bitchat + LXMF + XMPP   | Largest reference: five transports and ten routes      |

## Partner adapters

- [Meshtastic](https://github.com/jeremiah-k/medre-adapter-meshtastic)
- [MeshCore](https://github.com/jeremiah-k/medre-adapter-meshcore)
- [Bitchat](https://github.com/jeremiah-k/medre-adapter-bitchat) — LitChat backend requirements and Bluetooth notes
- [LXMF](https://github.com/jeremiah-k/medre-adapter-lxmf)
- [Matrix](https://github.com/jeremiah-k/medre-adapter-matrix)
- [SimpleX Chat](https://github.com/jeremiah-k/medre-adapter-simplexchat)
