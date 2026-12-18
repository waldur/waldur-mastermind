"""Read-only reports across the marketplace and the apps above it.

The statistics behind ``/api/marketplace-stats/`` and the statistics actions on
offerings and service providers. They aggregate what the marketplace, invoices,
support and promotions own, and change nothing, so this app sits above all of
them and imports what it reads instead of asking for it through marketplace
hooks. It mounts its routes on the marketplace's prefixes: paths, operation ids
and schema components are those clients already use.
"""
