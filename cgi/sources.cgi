#!/usr/bin/python3
import os, sys, json

parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.append(parent)
import deck

print("Content-Type: application/json\n\n")  # html markup follows
#sources_table = dict(
#    [ (source.name, { "url":source.urls, "type":type(source).__name__ }) for source in deck.sources ]
#    )

sources_table = { "sources" : [
    { "name":source.name,
      "urls":"<br>\n".join(source.urls),
      "type":type(source).__name__
    } for source in deck.sources
    ] }


print(json.dumps(sources_table, indent=2))



