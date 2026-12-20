from fastapi import FastAPI

from api.ext.v1.api_router import api_router


def test_external_api_excludes_account_and_android_routes():
    app = FastAPI()
    app.include_router(api_router)
    registered = {route.path for route in api_router.routes}
    assert not any(path.split("/")[1] in {"account", "android"} for path in registered)
    published = app.openapi()["paths"]
    for path in ("/messages/ban", "/messeges/ban"):
        assert "get" in published[path]
