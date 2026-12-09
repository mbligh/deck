#!/usr/bin/python3
import os, sys, json, cgi, pytz, urllib

parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.append(parent)
import deck

if len(sys.argv) > 1:
    source_name = sys.argv[1]
else:
    source_name = cgi.FieldStorage()['source'].value

sort_order = "inserted"
if len(sys.argv) > 2:
    sort_order = sys.argv[2]
elif 'sort' in cgi.FieldStorage():
    sort_order = cgi.FieldStorage()['sort'].value

est = pytz.timezone('US/Eastern') # Should be a per-user setting

result = { "source" : source_name , "entries" : [] }
if source_name in deck.source_lookup:
    source = deck.source_lookup[source_name]

    arguments = cgi.FieldStorage()

    #sources_table = dict(
    #    [ (source.name, { "url":source.url, "type":type(source).__name__ }) for source in deck.sources ]
    #    )

    json_entries = []
    for e in source.find():
        entry = deck.mongoDB_doc_to_json(e, tz=est)
        entry['source'] = source.name
        if deck.filter_link(entry['link']):
            continue
        # print(entry['link'], "UNFILTERED")
        # if deck.pocketable(entry['link']):       # move this test to pull time.
          #  entry['link']= 'pocket.cgi?url=' + urllib.parse.quote_plus(entry['link'])
        json_entries.append(entry)

    if sort_order == "title":
        json_entries = sorted(json_entries, key = lambda e : e.get("title"))
    else:
        json_entries = sorted(json_entries, key = lambda e : e.get("inserted", e.get("time")), reverse=True)
    for e in json_entries:
        if not "time" in e and "inserted" in e:
            e["time"] = e["inserted"]
    result["entries"] = json_entries

print("Content-Type: application/json\n\n")  # html markup follows
print(json.dumps(result, indent=2))



