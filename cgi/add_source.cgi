#!/usr/bin/python3
import os, sys, json, cgi, time, cgitb

parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.append(parent)
import deck

cgitb.enable()

print("Content-Type: text/html")
print("")
print("<html><pre>")
print("name", cgi.FieldStorage()["name"].value)
print("url", cgi.FieldStorage()["url"].value)
print("type", cgi.FieldStorage()["type"].value)

record = {
    "name" : cgi.FieldStorage()["name"].value,
    "urls" : cgi.FieldStorage()["url"].value,
    "format" : cgi.FieldStorage()["type"].value,
}

print("INSERTING")
try:
    result = deck.db_metadata["sources"].insert(record)
except:
    print("FAILED")
    raise

print("SUCCEDED")
print(result)

redirectURL = "sources"

