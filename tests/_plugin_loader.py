"""Shared test loader for importing the plugin package with minimal AstrBot stubs."""

from __future__ import annotations

import importlib
import importlib.util
from pathlib import Path
import sys
import types


PACKAGE_NAME = "astrbot_plugin_twitter_media"
PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def install_astrbot_stubs() -> None:
    if "astrbot.api.message_components" in sys.modules:
        return

    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    event = types.ModuleType("astrbot.api.event")
    star = types.ModuleType("astrbot.api.star")
    comp = types.ModuleType("astrbot.api.message_components")

    class _Config(dict):
        pass

    class _Logger:
        def info(self, *_args, **_kwargs):
            pass

        def warning(self, *_args, **_kwargs):
            pass

        def exception(self, *_args, **_kwargs):
            pass

    class _EventMessageType:
        GROUP_MESSAGE = "group_message"

    class _Filter:
        EventMessageType = _EventMessageType

        @staticmethod
        def event_message_type(_msg_type):
            return lambda fn: fn

        @staticmethod
        def command(_name):
            return lambda fn: fn

    class _Star:
        def __init__(self, context):
            self.context = context

    class _Plain:
        type = "Plain"

        def __init__(self, text: str):
            self.text = text

    class _Reply:
        type = "Reply"

        def __init__(self, id: str):
            self.id = id

    class _Image:
        type = "Image"

        def __init__(self, data: bytes):
            self.data = data

        @classmethod
        def fromBytes(cls, data: bytes):
            return cls(data)

    class _Video:
        type = "Video"

        def __init__(self, path: str):
            self.path = path

        @classmethod
        def fromFileSystem(cls, path: str):
            return cls(path)

    class _Node:
        type = "Node"

        def __init__(self, uin, name: str, content: list[object]):
            self.uin = uin
            self.name = name
            self.content = list(content)

    class _Nodes:
        type = "Nodes"

        def __init__(self, nodes: list[object]):
            self.nodes = list(nodes)

    api.AstrBotConfig = _Config
    api.logger = _Logger()
    event.AstrMessageEvent = object
    event.filter = _Filter()
    star.Context = object
    star.Star = _Star
    comp.Plain = _Plain
    comp.Reply = _Reply
    comp.Image = _Image
    comp.Video = _Video
    comp.Node = _Node
    comp.Nodes = _Nodes
    astrbot.api = api

    sys.modules.update(
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.star": star,
            "astrbot.api.message_components": comp,
        }
    )


def load_plugin_module(submodule: str):
    install_astrbot_stubs()
    if PACKAGE_NAME not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            PACKAGE_NAME,
            PLUGIN_ROOT / "__init__.py",
            submodule_search_locations=[str(PLUGIN_ROOT)],
        )
        assert spec is not None and spec.loader is not None
        pkg = importlib.util.module_from_spec(spec)
        sys.modules[PACKAGE_NAME] = pkg
        spec.loader.exec_module(pkg)
    return importlib.import_module(f"{PACKAGE_NAME}.{submodule}")
