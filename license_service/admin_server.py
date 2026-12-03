from .server import root, store
from .admin import create_admin_app
from .video import VideoService

app = create_admin_app(store, root, VideoService(store))
