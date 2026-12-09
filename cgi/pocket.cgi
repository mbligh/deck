#!/usr/bin/python3
import os, sys, requests, time, subprocess, pprint, codecs, cgi
from pocket import Pocket
# https://github.com/tapanpandita/pocket/blob/master/pocket.py
# sys.stdout.reconfigure(encoding='utf-8')  Python 3.7 only
# sys.stdout = codecs.getwriter("utf-8")(sys.stdout.detach())

parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.append(parent)
import deck

access_token='f539c5c7-3b29-fdcb-5530-f639ac'
consumer_key='94073-80c11a048911317a2f034fca'   # deck app.
pocket_instance = Pocket(consumer_key, access_token)

if len(sys.argv) > 1:
    url = sys.argv[1]
else:
    url = cgi.FieldStorage()['url'].value

(body, headers) = pocket_instance.add(url)

if int(body['item']['is_article']):
    redirectURL = "https://app.getpocket.com/read/" + body['item']['item_id']
else:
    redirectURL = url

print ("""Content-Type: text/html
Location: %s

<html>
<head>
<meta http-equiv="refresh" content="0;url=%s" />
<title>You are going to be redirected</title>
</head>

<body>
Redirecting... <a href="%s">Click here if you are not redirected</a>
</body>
</html>
""" % (redirectURL, redirectURL, redirectURL))
