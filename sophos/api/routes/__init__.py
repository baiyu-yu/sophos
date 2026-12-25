"""路由汇总。"""

from sophos.api.routes.auth import routes as auth_routes
from sophos.api.routes.avatars import routes as avatar_routes
from sophos.api.routes.connections import routes as connection_routes
from sophos.api.routes.files import routes as file_routes
from sophos.api.routes.health import routes as health_routes
from sophos.api.routes.logs import routes as log_routes
from sophos.api.routes.media import routes as media_routes
from sophos.api.routes.permissions import routes as permission_routes
from sophos.api.routes.plugins import routes as plugin_routes
from sophos.api.routes.prompts import routes as prompt_routes
from sophos.api.routes.providers import routes as provider_routes
from sophos.api.routes.sandbox import routes as sandbox_routes
from sophos.api.routes.search_providers import routes as search_provider_routes
from sophos.api.routes.settings import routes as settings_routes
from sophos.api.routes.stats import routes as stats_routes
from sophos.api.routes.stickers import routes as sticker_routes
from sophos.api.routes.tools import routes as tools_routes
from sophos.api.routes.workflows import routes as workflow_routes


def setup_routes(app, cors):
    app.router.add_routes(auth_routes)
    app.router.add_routes(avatar_routes)
    app.router.add_routes(file_routes)
    app.router.add_routes(health_routes)
    app.router.add_routes(connection_routes)
    app.router.add_routes(log_routes)
    app.router.add_routes(media_routes)
    app.router.add_routes(permission_routes)
    app.router.add_routes(plugin_routes)
    app.router.add_routes(prompt_routes)
    app.router.add_routes(provider_routes)
    app.router.add_routes(settings_routes)
    app.router.add_routes(sandbox_routes)
    app.router.add_routes(search_provider_routes)
    app.router.add_routes(stats_routes)
    app.router.add_routes(sticker_routes)
    app.router.add_routes(tools_routes)
    app.router.add_routes(workflow_routes)
    for route in list(app.router.routes()):
        cors.add(route)
