#!/usr/bin/python3
import os, sys

parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.append(parent)
import deck, HTML
# http://www.decalage.info/python/html

print("Content-Type: text/html\n\n")  # html markup follows

print("""
<html>
  <Title>Deck Sources</Title>
<head>
<style>
table {
  border-collapse: collapse;
  width: 100%;
}

th, td {
  text-align: left;
  padding: 8px;
}

tr:nth-child(even) {background-color: #f2f2f2;}
</style>
</head>
<body>
""")

sources_table = [(source.name, source.url, type(source).__name__,) for source in deck.sources]
print(HTML.table(sources_table))

print("""
</body>
</html>
""")


