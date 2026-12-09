#!/usr/bin/python3
import feedparser, pprint, pymongo, requests, time, os, re, datetime, pytz, json, http
# import youtube_dl, youtube
import yt_dlp
from collections import OrderedDict
import bs4
BeautifulSoup = bs4.BeautifulSoup
from dateutil import parser
from dateutil.tz import UTC
from urllib.parse import urljoin, urlparse

# TODO: make sources a tree rather than a flat list

client = pymongo.MongoClient("mongodb://titus:27017")
db_source = client.deck
db_metadata = client.deck_metadata

db_users = db_metadata["users"]
db_sources = db_metadata["sources"]

# youtube_api = youtube.API('', '', api_key='REDACTED')

def getUrl(url):
    agent = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
    response = requests.get(url, headers={'User-agent': agent, 'Accept-Encoding':'utf-8'})
    return(response.text)


def getSoup(url):
    for retries in range(5):
        time.sleep(2)
        soup = BeautifulSoup(getUrl(url), "html.parser")
        if not soup is None:
            return soup
    return None


def scrub(string):
    return str(string).encode('utf-8').decode('ascii','ignore')


def sanitize_filename(filename):
    filename = re.sub('[\s_-]+', '_', scrub(filename))
    filename = re.sub('[^\w._]', '', filename).strip()
    return filename


def fullmatchtv_items(url): # "https://fullmatchtv.com/rugby/"
    # for a in getSoup(url).findAll("a")
      #  href = a.get("href")
    for item in getSoup(url).findAll("div", {"class": "item-details"}):
        yield item.find("a").get("href")


def get_href_regex(url, pattern):
    for a in getSoup(url).findAll("a"):
        href = a.get("href", "")
        if re.search(pattern, href):
            yield href


def vidia_download(url):
    for a in getSoup(url).findAll("a", {"href": "#"}):
        if 'Original' in a.text:      # maybe better to scan for 'o' in "onclick" attr
            m = re.search(r"download_video\('(\w+)','(\w)','([a-zA-Z0-9_-]+)", a["onclick"])
            if not m:
                continue
            print(m.groups())
            (vid, mode, vhash) = m.groups()
            assert mode == "o", "incorrect mode: %s" % mode
            print("https://vidia.tv/dl?op=download_orig&id=%s&mode=o&hash=%s" % (vid, vhash))
            # https://vidia.tv/dl?op=download_orig&id=zhfx2w19q2ju&mode=o&hash=624330-156-146-1605806242-d70d3b795030418faf01c675dd995603
    return None

def search_limetorrents(search_url): # 'https://www.limetorrents.info/search/all/f1-1080p/date/1/'
    soup = getSoup(search_url)
    entries = []
    for ttname in soup.findAll('div', {"class":"tt-name"}):
        if len(ttname.findAll('a')) != 2:
            continue
        row = ttname.parent.parent
        print(row)
        a = ttname.findAll('a')[1]
        uid = a['href'].lstrip('/') # not ideal. want magnet here.
        title = a.text
        link = urljoin(search_url, a['href'])
        # EntryTorrent(source, uid, title, link)


def sanitize_html(html):
    html = scrub(html)
    # print(html, "\n-------------------------------------------")
    soup = BeautifulSoup(html, 'html.parser')
    html = scrub(soup.getText())
    html = re.sub(r"\s*\n\s*\n\s*", r"<p>\n", html)
    # TODO: make this into a configurable set of per feed filters?
    html = re.sub(r"Read more of this story at Slashdot.\s*", r"\n", html)
    html = re.sub(r"<p>\s*$", r"", html)
    # print(html, "\n============================================")
    return html


# There's no reliable API way to go from a custom URL page
# It's NOT the same as username even if that works for most cases (try "garnerish")
def youtube_channelid_from_url(url):
    url = url.rstrip('/')
    if url.endswith("/videos"):
        url = url[:-7]
    for link in getSoup(url).find_all("link"):
        if link.get("href", "").startswith("https://www.youtube.com/channel/UC"):
            return re.sub(r".*/", "", link["href"])


def youtube_videos(url):
    # Get these into an ordered list. Oldest to Newest.
    # Playlists seem to come oldest to newest, user video sets newest to oldest
    # https://github.com/ytdl-org/youtube-dl/blob/master/README.md#embedding-youtube-dl
    ydl = yt_dlp.YoutubeDL({"restrictfilenames":True, "dump_json": True, "extract_flat":True,
                                "quiet":True, "no_warnings": True,})
    info = ydl.extract_info(url, download=False)
    if info.get('extractor') == 'youtube:user':
        if info.get('url', '').startswith("https://www.youtube.com/playlist?list="):
            return youtube_videos(info['url'])
    try:
        return info['entries']
    except:
        print(scrub(info))
        raise


def youtube_playlistItems(playlistId, limit=600, already_id=None):
    items = []
    nextPageToken = None
    # Want to return when we hit one we already knew about here.
    # Results are newest -> oldest.
    print("get_playlistItems", playlistId, "limit=%s" % limit, "already_id=%s" % already_id)
    for i in range(limit//50):
        playlistItems = youtube_api.get("playlistItems", playlistId=playlistId, maxResults=50, pageToken=nextPageToken)
        print("get_playlistItems", playlistId, nextPageToken, len(playlistItems["items"]))
        halt = False
        for item in playlistItems["items"]:
            if already_id is not None and already_id == item["snippet"]["resourceId"]["videoId"]:
                halt = True
                break
            items.append(item) # if out of order problems appear, could append whole 50 ?
        if halt:
            break
        if "nextPageToken" in playlistItems:
            nextPageToken = playlistItems["nextPageToken"]
        else:
            break
    return items[::-1]        # reverse the list for insert, oldest -> newest


class Entry:
    def __init__(self, source, uid=None, title=None, summary=None, link=None, time=None):
        self.source = source
        self.id = uid
        self.title = title
        self.summary = summary
        self.link = link
        self.time = time

    def json(self, data={}):
        data["id"] = self.id
        data["title"] = self.title
        data["summary"] = self.summary
        data["link"] = self.link

        if self.source.time_enabled:
            data["time"] = self.time
        return dict([(k,v) for (k,v) in data.items() if v is not None])

    def __repr__(self):
        return 'ENTRY "%s"' % self.title


class EntryRSS(Entry):
# http://tips.slaw.ca/2019/technology/rss-feed-for-a-youtube-channel-or-playlist/
# https://github.com/RSS-Bridge/rss-bridge
    def __init__(self, source, rss):
        Entry.__init__(self, source)
        self.rss = rss
        try:
            self.id = scrub(rss.get("id", rss.link))
            self.title = scrub(rss.title)
            self.summary = sanitize_html(rss.get("summary", ""))
            self.link = rss.link if "link" in rss else None
            if "published_parsed" in rss:
                self.timestr = rss.published
            elif "updated_parsed" in rss:
                self.timestr = rss.updated
            else:
                self.timestr = None
            if self.timestr:
                self.time = parser.parse(self.timestr).astimezone(UTC)
        except:
            try:
                pprint.pprint(rss)
            except:
                print(rss)
            raise


class EntryRugby(Entry):
    def __init__(self, source, title, torrent, streaming):
        Entry.__init__(self, source)
        # print(f"EntryRugby | {title} | {torrent} | {streaming}")
        self.id = os.path.basename(torrent)
        # base = torrent.rstrip(".torrent").rstrip(".mkv")

        self.date = title.split()[-1]
        assert re.match("(\d\d)\.(\d\d)\.(\d\d\d\d)$", self.date), \
                f"EntryRugby found no date in title: {title}"
        self.date = re.sub("(\d\d)\.(\d\d)\.(\d\d\d\d)$", r"\3/\2/\1", self.date)
        self.title = re.sub(" [\d\.]+$", r" ", title) + self.date

        try:
            self.time = parser.parse(self.date).astimezone(UTC)
        except:
            print(base)
            print(self.date)
            raise
        self.summary = self.title
        self.torrent = torrent
        self.streaming = streaming
        # print("EntryRugby:", torrent, self.title, self.link, self.date)
        # Maybe convert to magnet using https://pypi.org/project/torrentool/


    def json(self):
        return Entry.json(self, {"torrent": self.torrent, "streaming": self.streaming})


class EntryLiveAuctioneers(Entry):
    def __init__(self, source, item):
        Entry.__init__(self, source)
        print("EntryLiveAuctioneers", item)
        self.json_data = item
        main_image = item["photos"][0]        # This might fail?
        spec = f'{item["sellerId"]}/{item["catalogId"]}/{item["itemId"]}_{main_image}_x.jpg'
        self.json_data["image_url"] = "https://p1.liveauctioneers.com/" + spec
        self.link = f"https://www.liveauctioneers.com/item/{item['itemId']}"


    def json(self):
        return Entry.json(self, self.json_data)       # Store everything we got back from the json


class EntryTorrent(Entry):
    def __init__(self, source, uid, title, link): # added, size, seeds, leach
        Entry.__init__(self, source, uid=uid, title=title, link=link)


## Source is defined as a collection of entries, with a unique ordering.
## Often they will have a date field, but this may not be present, or unique.

# Do multiple sources potentially feed into a single channel / folder / tag?

class Source:
    def __init__(self, name, urls, time_enabled=True, title_search=None):
        self.name = name
        assert not re.search(name, r'[/\. "$]'), 'Invalid character /\. "$ in Source name:' + name
        self.collection = name
        self.urls = urls if type(urls) is list else [urls]
        self.dirname = os.path.dirname(self.urls[0])
        self.entries = []
        self.time_enabled = time_enabled # disable this if the source provides garbage time


    def update(self):
        for entry in self.entries:
            assert entry.id, "Entry has no ID: %s" % scrub(entry)
            record = entry.json()
            now = datetime.datetime.utcnow()
            result = db_source[self.collection].update({"id":entry.id}, {"$set":record}, upsert=True)
            if not result["updatedExisting"]:
                record["inserted"] = now
                if not record.get("time", None):
                    record["time"] = now
                db_source[self.collection].update({"id":entry.id}, record)
                print(f'INSERT {self.name} {record["id"]} {record.get("time", None)} "{record["title"]}"')
                print(record)
            # We want _id to be a sequence number here. Not sure how that works with upsert.
            # id is uniqueness, and _id is sequence? Always go oldest to newest
            # Seems like we want to use the insert time, but only if upsert was insert, not update


    def first_insert():
        pass


    def find(self, *args, **kwargs):
        return db_source[self.collection].find(*args, **kwargs)  # returns a mongodb cursor


    def find_latest_record(self):
        cursor = self.find({"$query": {}, "$orderby": {"$natural" : -1}}).limit(1)
        try:
            return cursor.next()
        except StopIteration:
            return None


    def __repr__(self):
        return "%s %s" % (type(self).__name__, self.name)


class SourceRSS(Source):
    filters = { "Digg" : [ ("SPONSORED", "kicker"), ("AFFILIATE", "kicker") ] }

    def rss_filter(self, rss_entry):
        for (substr, field) in SourceRSS.filters.get(self.name, []):
            if substr in rss_entry[field]:
                return True
        return False

    def update(self):
        self.entries = []
        for url in self.urls:
            print("SourceRSS", self.name, "UPDATE", url)
            try:
                rss = feedparser.parse(url)
            except http.client.IncompleteRead:
                continue
            for r in rss.entries:
                if self.rss_filter(r):
                    continue
                # Make sure we end up with oldest first here
                self.entries.insert(0, EntryRSS(self, r))
        Source.update(self)


class SourceRugby(Source):
    def update(self):
        self.entries = []
        for url in self.urls:
            soup = getSoup(url)
            for row in soup.find_all("div", class_="row"):
                try:
                    title = row.find("strong")
                    if not title:
                        continue                          # Invalid row
                    title = title.text
                    if not re.search(" \d+\d+\.\d+\d+\.\d+\d+", title):    # Oddball eg. weekly summary
                        continue
                    torrent = streaming = None
                    for a in row.find_all("a", href=True):
                        if torrent is None and a["href"].endswith(".torrent"):
                            torrent = urljoin(url, a["href"])
                        if streaming is None and a["href"].startswith("https://mega.nz/"):
                            streaming = a["href"]
                    # Make sure we add oldest first here
                    self.entries.insert(0, EntryRugby(self, title, torrent, streaming))
                except:
                    print(row.prettify())
                    raise
        Source.update(self)


# https://www.liveauctioneers.com/content/catalog/417714?page=1&pageSize=9999
class SourceLiveAuctioneers(Source):
    def update(self):
        self.entries = []
        for url in self.urls:
            try:
                assert url.startswith("https://www.liveauctioneers.com/")
                catalog = re.match("^\d+", urlparse(url).path.rstrip('/').split('/')[-1])[0]
            except:
                print(f"Invalid URL {url}")
                raise
            data_url = f"https://www.liveauctioneers.com/content/catalog/{catalog}"
            json_data = json.loads(getUrl(data_url + "?page=1&pageSize=9999"))
            for item in json_data['payload']['items']:
                print(item)
                self.entries.append(EntryLiveAuctioneers(self, item))
                print(self.entries[-1])

        Source.update(self)


class SourceYouTubePlaylist(Source):        # via youtube-dl. No dates.
    # To find the channel ID, go to the page, do view source and search for "channelId"
    # If you want a whole channel, there's a hidden "uploads" playlist for each channel.
    # Seems to be re.sub('^UC', 'UU', channel_id)
    def update(self):
        self.entries = []
        for url in self.urls:
            for video in youtube_videos(url):
                # Make sure we add oldest first here
                self.entries.append(Entry(self,
                    link = "https://www.youtube.com/watch?v=" + video["url"],
                    uid = video["id"],
                    title = scrub(video["title"]),
                ))
        Source.update(self)

deprecated = """

class SourceYouTubeChannel(Source):        # via youtube-dl
    def update(self):
        self.entries = []
        for url in self.urls:
            print("SourceYouTubeChannel", url)
            for video in youtube_videos(url):
                # Make sure we add oldest first here
                self.entries.insert(0, Entry(self,
                    link = "https://www.youtube.com/watch?v=" + video["url"],
                    uid = video["id"],
                    title = scrub(video["title"]),
                ))
        # print("\n".join([e.title for e in self.entries]))
        Source.update(self)


# If you want a whole channel, there's a hidden "uploads" playlist for each channel.
# Seems to be re.sub('^UC', 'UU', channel_id)
class SourceYouTubePlaylistID(Source):       # via youtube API
    def update(self):
        latest_record = self.find_latest_record()
        latest_id = latest_record["id"] if latest_record else None
        self.entries = []
        for url in self.urls:
            plid = re.sub(r'.*\?list=', '', url) # Cache this on __init__ or something.
            for item in youtube_playlistItems(plid, limit=1000, already_id=latest_id):
                # TODO: error handling robustness
                if not item["snippet"]["resourceId"]["kind"] == "youtube#video":
                    continue
                vid = item["snippet"]["resourceId"]["videoId"]
                # Make sure we add oldest first here
                self.entries.append(Entry(self,
                    link = "https://www.youtube.com/watch?v=" + vid,
                    uid = vid,
                    title = scrub(item["snippet"]["title"]),
                    time = parser.parse(item["snippet"]["publishedAt"]).astimezone(UTC)
                ))
        Source.update(self)
"""


def mongoDB_doc_to_json(doc, tz=pytz.utc):
    result = {}
    for (k,v) in doc.items():
        # print(k,v)
        if k == "_id":
            continue
        if type(v) is datetime.datetime:
            # print(v, "===>", v.replace(tzinfo=pytz.utc).astimezone(tz))
            tztime = v.replace(tzinfo=pytz.utc).astimezone(tz)
            result[k] = tztime.strftime("%Y-%m-%d %H:%M:%S.%f %Z")
            # print(str(v), "===>", result[k])
        else:
            result[k] = str(v)
    return result

unpocketable_prefix = ["bbc.co.uk/programmes/", "youtube", "www.youtube"]
unpocketable_postfix = [".torrent"]

def urlbody(url):
    parsed = urlparse(url)
    return parsed.netloc + parsed.path

def pocketable(url):
    stripped = urlbody(url)
    for prefix in unpocketable_prefix:
        if stripped.startswith(prefix):
            return False
    for postfix in unpocketable_postfix:
        if stripped.endswith(postfix):
            return False
    return True


def export_all(data_path, metadata_path):
    for collection in db_metadata.collection_names():
        target = os.path.join(metadata_path, collection)
        print("EXPORT", collection, target)
        export_collection(db_metadata[collection], target)

    for collection in db_source.collection_names():
        target = os.path.join(data_path, collection)
        print("EXPORT", collection, target)
        export_collection(db_source[collection], target)


def export_collection(collection, filename):
    records = [mongoDB_doc_to_json(doc) for doc in collection.find()]
    json.dump(records, open(filename, "w"), indent=4)
    print(len(records), " ---> ", filename)


def import_collection(filename, collection, drop=False):
    data = json.load(open(filename, "r"))
    assert type(data) is list, "Top data type in %s is %s" % (filename, type(data))
    if drop:
        collection.drop()
    for row in data:
        collection.insert(row)
    print(len(data), " <--- ", filename)

filter_link_regex = ["^www.bloomberg.com/?$",
                     "^www.bloomberg.com/news/audio/",
                     "^www.bloomberg.com/news/videos/",
                     "^newslookup.com",
                    ]

def filter_link(url):
    link = urlbody(url)
    for regex in filter_link_regex:
        if re.search(regex, link):
            return True
    return False

# TODO: make this lazy eval, load on first use.
sources = []
# for row in db_sources.find():
for row in json.load(open("/home/mbligh/src/deck/metadata/sources"))[-1:]:
    # Dynamically build this from subclassess of Source? or just drop the check?
    # assert row["format"] in ["RSS", "YouTubePlaylist", "YouTubeChannel", "Rugby"]
    class_type = eval('Source' + row["format"])
    time_enabled = json.loads(row["time_enabled"]) if "time_enabled" in row else True
    title_search = json.loads(row["title_search"]) if "title_search" in row else None

    sources.append(class_type(row["name"], row["urls"], time_enabled=time_enabled,
                     title_search=title_search))
x = """
    expression = 'Source' + row["format"] + '(row["name"], row["urls"]'
    if "time_enabled" in row:
        expression += ", time_enabled=" + row["time_enabled"].title() # true/false -> True/False
    if "title_search" in row:
        expression += ", time_enabled=" + row["time_enabled"].title() # true/false -> True/False
    for parameter in ["time_enabled", "title_search"]:
        if parameter in row:
            value = row[parameter]
            expression += ", " + parameter + "=value"
    sources.append(eval(expression + ')'))
"""

source_lookup = dict( (source.name, source) for source in sources )
