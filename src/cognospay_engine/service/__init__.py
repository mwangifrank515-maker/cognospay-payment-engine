"""Service mode: run the engine as an HTTP service so any language can use it.

    cognospay-engine service init-db
    cognospay-engine service create-key --name backoffice --admin
    cognospay-engine service serve        # the API
    cognospay-engine service worker       # reconciler + webhook delivery

Install with ``pip install "cognospay-engine[service]"``. See docs/SERVICE.md.
"""
