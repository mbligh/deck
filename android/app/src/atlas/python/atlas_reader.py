"""The internal Android build exposes a fixed set of reader actions to /mobile."""
import json
from urllib.parse import urlsplit, parse_qs

import certifi
from pymongo import MongoClient
from pymongo.errors import OperationFailure, PyMongoError

from dashboard.reader import Reader, ARTICLE_PAGE_SIZE, ArticleIndexing

# Standard Atlas seed list. Android has no resolv.conf for dnspython SRV lookups.
SEEDS = [f"ac-67h1ssa-shard-00-0{i}.k6xhni1.mongodb.net:27017" for i in range(3)]


def connect(password):
    return MongoClient(SEEDS, username="deck-android", password=password, authSource="admin",
                       replicaSet="atlas-qumfc7-shard-0", tls=True, tlsCAFile=certifi.where(),
                       appname="Deck Android", serverSelectionTimeoutMS=12000,
                       connectTimeoutMS=8000, socketTimeoutMS=20000, maxPoolSize=4).deck


def dispatch(reader, path, body):
    if body is not None:
        actions = {"/api/read": reader.change_read, "/api/archive": reader.change_archive,
                   "/api/bookmark": reader.change_bookmark}
        if path not in actions or not isinstance(body, dict):
            raise ValueError("Unsupported reader action")
        return actions[path](body)
    url = urlsplit(path)
    if url.scheme or url.netloc:
        raise ValueError("Invalid reader address")
    params = parse_qs(url.query, max_num_fields=1000)
    if url.path == "/api/sources":
        return reader.sources()
    if url.path == "/api/source-rss":
        return reader.source_rss(int(params["id"][0]))
    if url.path.startswith("/api/articles/"):
        return reader.detail(url.path.removeprefix("/api/articles/"))
    sources = [int(n) for n in params.get("source", [])]
    view = params.get("view", ["unarchived"])[0]
    if url.path == "/api/refresh":
        return reader.refresh(sources, view, int(params.get("limit", [ARTICLE_PAGE_SIZE])[0]))
    if url.path == "/api/articles":
        offset = int(params.get("offset", [0])[0])
        if 0 <= offset <= 100000:
            return reader.list(sources, offset, view=view)
    raise ValueError("Unsupported reader request")


class Client:
    def __init__(self, password):
        self.db = connect(password)
        self.reader = None

    def request(self, payload):
        # Called on a single background worker. Never return driver diagnostics,
        # URI components or exception text to the page.
        request = json.loads(payload)
        response = {"id": request["id"]}
        try:
            if self.reader is None:
                self.reader = Reader(self.db)
            result = dispatch(self.reader, request["path"], request.get("body"))
            if result is None:
                response["error"] = "Article or source no longer available."
            else:
                response["data"] = result
        except OperationFailure:
            response["error"] = "Atlas denied access. Check the Deck Android account."
        except PyMongoError:
            response["error"] = "Cannot reach Atlas. Check connectivity and IP access, then refresh."
        except RuntimeError:
            response["error"] = "Check the Deck database version."
        except ArticleIndexing:
            response["error"] = "This article is still being indexed. Try again after the downloader assigns its reading state."
        except (ValueError, KeyError):
            response["error"] = "Article or feed unavailable. Refresh and try again."
        return json.dumps(response, separators=(",", ":"))
