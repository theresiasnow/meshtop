"""Local read-only HTTP/JSON API for MeshTop's runtime state (see docs/api.md).

Standard library only, and no UI imports: a client reaches MeshTop through this contract, never by
importing it. The runtime owns every physical connection; this layer only reads its state.
"""
