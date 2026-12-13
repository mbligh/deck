"""Conservative rendering of supported Schema.org JSON-LD content."""
import json
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

SCHEMA_CONTEXTS = {"https://schema.org", "http://schema.org"}


def schema_context(context):
    if isinstance(context, str):
        return context.rstrip("/") in SCHEMA_CONTEXTS
    if isinstance(context, list):
        return any(schema_context(value) for value in context)
    if isinstance(context, dict):
        return schema_context(context.get("@vocab"))
    return False


def schema_type(node, kind, context):
    types = node.get("@type", [])
    if isinstance(types, str):
        types = [types]
    return isinstance(types, list) and any(
        t in (f"https://schema.org/{kind}", f"http://schema.org/{kind}") or
        (context and t == kind) for t in types)


def recipe_nodes(value, context=False):
    """Only top-level graph/main-entity nodes, not recommended recipes."""
    if isinstance(value, list):
        for node in value:
            yield from recipe_nodes(node, context)
    elif isinstance(value, dict):
        if "@context" in value:
            context = schema_context(value["@context"])
        if schema_type(value, "Recipe", context):
            yield value
        for key in ("@graph", "mainEntity"):
            yield from recipe_nodes(value.get(key), context)


def text_value(value):
    return value.strip() if isinstance(value, str) else ""


def safe_url(value, base_url):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        url = urljoin(base_url or "", value.strip())
        parts = urlsplit(url)
        if parts.scheme in ("https", "http") and parts.hostname and parts.username is None:
            return url
    except ValueError:
        pass
    return None


def identity(value, base_url):
    if isinstance(value, dict):
        value = value.get("@id") or value.get("url")
    url = safe_url(value, base_url)
    if url:
        p = urlsplit(url)
        return p.hostname, p.path.rstrip("/") or "/"


def recipe_json(soup, base_url):
    recipes = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or script.get_text())
        except (ValueError, RecursionError):
            continue
        try:
            recipes.extend(recipe_nodes(data))
        except RecursionError:
            continue
    # A recipe embedded in another document is not the primary recipe.
    if base_url:
        targets = {identity(base_url, base_url)}
        # Syndicated recipes can legitimately use the original publisher's
        # canonical URL (even on a different hostname).
        canonicals = {identity(tag.get("href"), base_url)
                      for tag in soup.select('link[rel="canonical"]')}
        canonicals.discard(None)
        if len(canonicals) == 1:
            targets.update(canonicals)
        matches = []
        unknown = []
        for node in recipes:
            ref = node.get("url") or node.get("mainEntityOfPage") or node.get("@id")
            if not ref:
                unknown.append(node)
            elif identity(ref, base_url) in targets:
                matches.append(node)
        recipes = matches or unknown
    unique = {json.dumps(node, sort_keys=True): node for node in recipes}
    return next(iter(unique.values())) if len(unique) == 1 else None


def instruction_blocks(value, depth=0):
    """Validate all instructions, including ordered nested HowToSections."""
    if depth > 32:
        return None
    if isinstance(value, str):
        return [("step", value.strip())] if value.strip() else None
    if isinstance(value, list):
        blocks = []
        for child in value:
            parsed = instruction_blocks(child, depth + 1)
            if not parsed:
                return None
            blocks.extend(parsed)
        return blocks or None
    if not isinstance(value, dict):
        return None
    if schema_type(value, "HowToSection", True):
        name = text_value(value.get("name"))
        children = instruction_blocks(value.get("itemListElement"), depth + 1)
        return ([("section", name)] if name else []) + children if children else None
    if schema_type(value, "HowToStep", True) or schema_type(value, "HowToDirection", True):
        text = text_value(value.get("text"))
        return [("step", text)] if text else None
    if schema_type(value, "ListItem", True):
        return instruction_blocks(value.get("item"), depth + 1)
    return None


def normalize_text(value):
    return " ".join(value.split())


def ingredient_blocks(soup, ingredients):
    """Recover optional group headings from HTML only when every ingredient
    matches the structured list, in order. Never guess group boundaries."""
    flat = [(None, ingredients)]
    articles = soup.select("main article")
    if len(articles) != 1:
        return flat
    article = articles[0]
    headings = [n for n in article.find_all(re.compile(r"^h[1-6]$"))
                if n.get_text(" ", strip=True).casefold() == "ingredients"]
    if len(headings) != 1:
        return flat
    heading = headings[0]
    level = int(heading.name[1])
    expected = [normalize_text(i) for i in ingredients]
    groups = []
    name = None
    current = []
    index = 0
    for node in heading.next_elements:
        if not getattr(node, "name", None):
            continue
        if not any(parent is article for parent in node.parents):
            break
        if re.fullmatch(r"h[1-6]", node.name):
            if int(node.name[1]) <= level:
                break
            if current:
                groups.append((name, current))
                current = []
            name = node.get_text(" ", strip=True)
        elif node.name in ("div", "li", "p") and not node.find(["div", "li", "p", "h2", "h3", "h4", "h5", "h6"]):
            if normalize_text(node.get_text(" ", strip=True)) == expected[index]:
                current.append(ingredients[index])
                index += 1
                if index == len(expected):
                    groups.append((name, current))
                    return groups
    return flat


def image_url(value, base_url):
    if isinstance(value, list):
        return next((url for item in value if (url := image_url(item, base_url))), None)
    if isinstance(value, dict):
        value = value.get("url") or value.get("contentUrl")
    return safe_url(value, base_url)


def render_recipe(raw, base_url=None):
    """Return safe semantic HTML for one complete Recipe, or None for fallback."""
    source = BeautifulSoup(raw, "lxml")
    recipe = recipe_json(source, base_url)
    if not recipe or str(recipe.get("isAccessibleForFree", True)).lower() == "false":
        return None
    name = text_value(recipe.get("name")) or text_value(recipe.get("headline"))
    ingredients = recipe.get("recipeIngredient")
    steps = instruction_blocks(recipe.get("recipeInstructions"))
    if (not name or not isinstance(ingredients, list) or not ingredients or
            not all(text_value(i) for i in ingredients) or not steps):
        return None
    ingredients = [i.strip() for i in ingredients]
    out = BeautifulSoup("<html><body></body></html>", "html.parser")
    body = out.body

    def add(parent, tag, text=None, **attrs):
        node = out.new_tag(tag, attrs=attrs)
        if text:
            node.string = text
        parent.append(node)
        return node

    photo = image_url(recipe.get("image"), base_url) or image_url(recipe.get("thumbnailUrl"), base_url)
    if photo:
        add(body, "img", src=photo, alt=name)
    # Deck already renders the article title separately.
    intro = text_value(recipe.get("articleBody")) or text_value(recipe.get("description"))
    for paragraph in re.split(r"\n+", intro):
        if paragraph.strip():
            add(body, "p", paragraph.strip())
    for key, label in (("recipeYield", "Yield"), ("prepTime", "Prep time"),
                       ("cookTime", "Cook time"), ("totalTime", "Total time")):
        value = recipe.get(key)
        value = ", ".join(text_value(v) for v in value if text_value(v)) if isinstance(value, list) else text_value(value)
        if value:
            add(body, "p", f"{label}: {value}")
    add(body, "h2", "Ingredients")
    for heading, items in ingredient_blocks(source, ingredients):
        if heading:
            add(body, "h3", heading)
        ul = add(body, "ul")
        for item in items:
            add(ul, "li", item)
    add(body, "h2", "Preparation")
    number = 0
    for kind, text in steps:
        if kind == "section":
            add(body, "h3", text)
        else:
            number += 1
            add(body, "h4", f"Step {number}")
            add(body, "p", text)
    return str(out)
