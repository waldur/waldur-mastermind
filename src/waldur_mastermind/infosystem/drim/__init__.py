"""DRIM (Disaster Recovery Infosystem Manifest): Waldur's side.

``manifest`` writes an infosystem as a ``drim/v1beta1`` manifest, ``preflight``
checks it against a target's capability descriptor, and ``protocol`` is
the §9 operation queue an external DR service (the site agent) talks to: it
captures, transfers, validates and recovers, while Waldur only plans and
records.

The schemas and the capability descriptor under ``spec/`` are copied from the
DRIM specification (https://github.com/waldur/drim-spec) and pinned to a
spec commit in ``spec/SPEC.json``; update them from the spec, not here.
"""
