import os
import re
import html
import json
import hashlib
import math
import threading
import time
from collections import Counter
from difflib import SequenceMatcher, get_close_matches
from urllib.parse import quote, urljoin, urlparse

import numpy as np
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components


# ------------------------------------------------------------
# PAGE CONFIGURATION
# ------------------------------------------------------------
st.set_page_config(
    page_title="Livat Hammersmith Search",
    page_icon="🛍️",
    layout="wide",
    initial_sidebar_state="collapsed",
)

SITE_URL = "https://preprod.livli.com/hammersmith/en"

LIVAT_LOGO_URL = (
    "https://images.ctfassets.net/vy8x7x5kxmef/"
    "27fmsyCnbniUE3l4KAgNIG/"
    "bf2879e358e7757d7f50fd8eef8f0705/livat.svg"
)

DATA_FILE = "livli_search_data_clean.csv"


# ------------------------------------------------------------
# SEARCH SUGGESTIONS: CONFIG (feature flag, thresholds, limits)
# ------------------------------------------------------------
def _env_flag(name, default=True):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() not in ("0", "false", "off", "no")


def _env_number(name, default, cast=int, low=None, high=None):
    """Read a numeric setting; fall back to the default if it is missing or invalid."""
    try:
        value = cast(os.getenv(name, default))
    except (TypeError, ValueError):
        return default
    if low is not None:
        value = max(low, value)
    if high is not None:
        value = min(high, value)
    return value


SUGGESTIONS_CONFIG = {
    # Feature flag. Turn off with:  LIVAT_SUGGESTIONS=0
    "enabled": _env_flag("LIVAT_SUGGESTIONS", True),
    # Stop once this many suggestions are found.
    "limit": _env_number("LIVAT_SUGGESTION_LIMIT", 5, int, 1, 10),
    # Trigger when primary search has fewer results than this ...
    "min_results": _env_number("LIVAT_MIN_RESULTS", 1, int, 0),
    # ... or when its best score is below this (see search_data scoring).
    "min_top_score": _env_number("LIVAT_MIN_TOP_SCORE", 20, int, 0),
    # Tier 1: minimum spelling similarity (0-1) to suggest a name.
    "fuzzy_min": 0.75,
    # Offer "Did you mean ...?" only when the best similarity is this high.
    "corrected_min": 0.80,
    # Pages with these content_status values are not suggested.
    "inactive_statuses": {
        "error", "failed", "not_found", "404", "empty", "inactive", "closed",
    },
    # Only these categories are suggested (shops and restaurants).
    "categories": ("Shops", "Food & Drink"),
    # False (default): nearby / popular / featured pages are the LAST fallback
    # and are used only when nothing relevant was found. True: also use them
    # to fill leftover slots after relevant suggestions.
    "pad_with_popular": False,
    # Optional visitor coordinates. Set these only from an approved location source.
    "user_lat": os.getenv("LIVAT_USER_LAT", "").strip(),
    "user_lon": os.getenv("LIVAT_USER_LON", "").strip(),
    # Maximum distance for the nearby tier.
    "nearby_radius_km": _env_number("LIVAT_NEARBY_RADIUS_KM", 10.0, float, 0.1),
}

LOG_FILE = os.path.join("search_logs", "events.jsonl")


def log_event(event, **fields):
    """Append one analytics event (JSON line). Never breaks the app."""
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        record = {"ts": round(time.time(), 3), "event": event, **fields}
        with open(LOG_FILE, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


@st.cache_data(ttl=60, show_spinner=False)
def click_counts():
    """How often each URL was clicked from suggestions (used for POPULAR)."""
    counts = Counter()
    try:
        with open(LOG_FILE, encoding="utf-8") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if item.get("event") == "suggestion_click" and item.get("url"):
                    counts[item["url"]] += 1
    except OSError:
        pass
    return counts


# Click-through: suggestion links go through ?go=<url> so the click is
# logged, then the visitor is sent on to the real page.
_go_url = str(st.query_params.get("go", "")).strip()
if _go_url:
    _allowed = urlparse(SITE_URL).netloc
    if urlparse(_go_url).scheme in ("http", "https") and urlparse(_go_url).netloc == _allowed:
        log_event(
            "suggestion_click",
            url=_go_url,
            query=str(st.query_params.get("sq", "")),
            reason=str(st.query_params.get("r", "")),
            tier=str(st.query_params.get("t", "")),
        )
        _target = json.dumps(_go_url)
        components.html(
            f"<script>try{{window.top.location.replace({_target});}}"
            f"catch(e){{window.location.replace({_target});}}</script>",
            height=0,
        )
        st.markdown(f"Opening the page... [Continue]({_go_url})")
    else:
        st.error("That link is not allowed.")
    st.stop()


def _img(photo_id, width=700):
    return (
        f"https://images.unsplash.com/{photo_id}"
        f"?auto=format&fit=crop&w={width}&q=85"
    )


# ------------------------------------------------------------
# HOMEPAGE IMAGES
# ------------------------------------------------------------
MAIN_IMAGES = {
    "Shops": _img("photo-1441986300917-64674bd600d8", 900),
    "Food & Drink": _img("photo-1517248135467-4c7edcad34c4", 900),
    "Services": _img("photo-1497366754035-f200968a6e72", 900),
    "Offers & Events": _img("photo-1492684223066-81342ee5ff30", 900),
}

SHOP_CATEGORY_IMAGES = {
    "Fashion": _img("photo-1483985988355-763728e1935b"),
    "Womenswear": _img("photo-1485230895905-ec40ba36b9bc"),
    "Menswear": _img("photo-1516257984-b1b4d707412e"),
    "Childrenswear": _img("photo-1519238263530-99bdd11df2ea"),
    "Footwear": _img("photo-1543163521-1bf539c55dd2"),
    "Accessories & Watches": _img("photo-1523170335258-f5ed11844a49"),
    "Electronic & Media": _img("photo-1511707171634-5f897ff02aa9"),
    "Grocery": _img("photo-1542838132-92c53300491e"),
    "Bank": _img("photo-1444653614773-995cb1ef9efa"),
    "Home & Decor": _img("photo-1555041469-a586c61ea9bc"),
    "Health & Wellness": _img("photo-1544367567-0f2fcb009e0b"),
    "Pharmacy & Optometry": _img("photo-1511499767150-a48a237f0083"),
    "Perfumery": _img("photo-1541643600914-78b084683601"),
    "Sport": _img("photo-1461896836934-ffe607ba8211"),
    "Other": _img("photo-1497366811353-6870744d04b2"),
}

FOOD_IMAGES = {
    "Coffee": _img("photo-1495474472287-4d71bcdd2085"),
    "Tea": _img("photo-1544787219-7f47ccb76574"),
    "Juice": _img("photo-1600271886742-f049cd451bba"),
    "Food": _img("photo-1504674900247-0877df9cc836"),
}

SERVICE_IMAGES = {
    "Banking": _img("photo-1450101499163-c8848c66ca85"),
    "Mobile & Technology": _img("photo-1519389950473-47ba0277781c"),
    "Health & Optical": _img("photo-1576091160399-112ba8d25d1d"),
    "Community & Other Services": _img("photo-1521737711867-e3b97375f902"),
}

EVENT_IMAGES = {
    "Offers": _img("photo-1607083206968-13611e3d76db"),
    "Events": _img("photo-1506157786151-b8491531f063"),
    "What's On": _img("photo-1514525253161-7a46d19cd819"),
}

SHOP_IMAGES = {
    "Atelier100": _img("photo-1490481651871-ab68de25d43d"),
    "Bluebird - 1": _img("photo-1445205170230-053b83016050"),
    "Clarks": _img("photo-1543163521-1bf539c55dd2"),
    "EE": _img("photo-1556656793-08538906a9f8"),
    "Foot Locker": _img("photo-1552346154-21d32810aba3"),
    "Frame": _img("photo-1576091160550-2173dba999ef"),
    "H&M": _img("photo-1485230895905-ec40ba36b9bc"),
    "IKEA": _img("photo-1555041469-a586c61ea9bc"),
    "JD Sports": _img("photo-1461896836934-ffe607ba8211"),
    "Library of Things": _img("photo-1494438639946-1ebd1d20bf85"),
    "Lidl": _img("photo-1542838132-92c53300491e"),
    "Lidl-1": _img("photo-1604719312566-8912e9c8a213"),
    "Metro Bank": _img("photo-1444653614773-995cb1ef9efa"),
    "NatWest Bank": _img("photo-1486406146926-c627a92ad1ab"),
    "O2": _img("photo-1511707171634-5f897ff02aa9"),
    "Primark": _img("photo-1483985988355-763728e1935b"),
    "Sainsbury’s": _img("photo-1604719312566-8912e9c8a213"),
    "Santander": _img("photo-1460925895917-afdab827c52f"),
    "Sook": _img("photo-1473186505569-9c61870c11f9"),
    "Specsavers": _img("photo-1511499767150-a48a237f0083"),
    "The Fragrance Shop": _img("photo-1541643600914-78b084683601"),
    "Three": _img("photo-1598327105666-5b89351aff97"),
    "Chamber 9": _img("photo-1414235077428-338989a2e8c0"),
    "Costa Coffee": FOOD_IMAGES["Coffee"],
    "IKEA Restaurant": _img("photo-1555396273-367ea4eb4db5"),
    "Wasabi": _img("photo-1579871494447-9811cf80d66c"),
}


# ------------------------------------------------------------
# CATEGORIES
# ------------------------------------------------------------
CATEGORIES = {
    "Shops": [
        "Fashion", "Womenswear", "Menswear", "Childrenswear",
        "Footwear", "Accessories & Watches", "Electronic & Media",
        "Grocery", "Bank", "Home & Decor", "Health & Wellness",
        "Pharmacy & Optometry", "Perfumery", "Sport", "Other",
    ],
    "Food & Drink": ["Coffee", "Tea", "Juice", "Food"],
    "Services": [
        "Banking", "Mobile & Technology", "Health & Optical",
        "Community & Other Services",
    ],
    "Offers & Events": ["Offers", "Events", "What's On"],
}

KNOWN_SHOP_CATEGORIES = {
    "Atelier100": [
        "Accessories & Watches", "Womenswear", "Menswear",
        "Home & Decor", "Other",
    ],
    "Bluebird - 1": ["Fashion", "Accessories & Watches"],
    "Clarks": ["Footwear"],
    "EE": ["Electronic & Media"],
    "Foot Locker": ["Footwear", "Menswear"],
    "Frame": ["Health & Wellness"],
    "H&M": ["Fashion", "Womenswear", "Menswear", "Childrenswear"],
    "IKEA": ["Home & Decor"],
    "JD Sports": ["Sport"],
    "Library of Things": ["Other"],
    "Lidl": ["Grocery"],
    "Lidl-1": ["Fashion", "Menswear", "Womenswear", "Grocery"],
    "Metro Bank": ["Bank"],
    "NatWest Bank": ["Bank"],
    "O2": ["Electronic & Media"],
    "Primark": ["Womenswear", "Menswear", "Childrenswear", "Home & Decor"],
    "Sainsbury’s": ["Grocery"],
    "Santander": ["Bank"],
    "Sook": ["Other"],
    "Specsavers": ["Pharmacy & Optometry", "Accessories & Watches"],
    "The Fragrance Shop": ["Perfumery"],
    "Three": ["Electronic & Media"],
}

NON_DIRECTORY_TERMS = [
    "cookie notice", "privacy policy", "terms and conditions",
    "contact us", "accessibility", "christmas at livat",
    "site map", "sitemap", "legal notice",
]


# ------------------------------------------------------------
# CSS / DESIGN
# ------------------------------------------------------------
# Geometry shared by the header band, search bar and dropdown.
# Change these in one place to move the whole search area.
st.markdown(
    """
<style>
:root {
    color-scheme: light;
    --band-bg: #f7f3ef;
    --band-line: #e3d8cf;
    --search-left: clamp(170px, 20vw, 300px);
    --search-right: clamp(1rem, 10vw, 180px);
    --search-top: 28px;
    --search-h: 48px;
    --band-h: 76px;
}

html, body, .stApp,
[data-testid="stAppViewContainer"],
[data-testid="stMain"] {
    background: #ffffff !important;
}

/* Hide Streamlit's own header so our beige band is the header */
[data-testid="stHeader"] {
    background: transparent !important;
    z-index: 1 !important;
}

.stApp::before,
.stApp::after {
    content: "";
    position: fixed;
    z-index: 0;
    pointer-events: none;
    border: clamp(22px,3.2vw,54px) solid #ffdf00;
    border-radius: 50%;
}
.stApp::before {
    width: clamp(330px,36vw,650px);
    height: clamp(520px,58vw,850px);
    left: clamp(-520px,-25vw,-280px);
    bottom: clamp(-560px,-30vw,-300px);
    transform: rotate(-22deg);
}
.stApp::after {
    width: clamp(360px,39vw,700px);
    height: clamp(170px,20vw,360px);
    right: clamp(-520px,-27vw,-260px);
    bottom: clamp(-290px,-17vw,-150px);
    transform: rotate(-30deg);
}

[data-testid="stAppViewContainer"] > .main,
[data-testid="stMainBlockContainer"],
.block-container {
    position: relative;
    z-index: 1;
}

.block-container {
    width: 100% !important;
    max-width: 1600px !important;
    min-height: calc(100vh - 1rem);
    padding: calc(var(--band-h) + 1rem) clamp(1.25rem,3.5vw,3.5rem) 2.5rem !important;
}

.section-title {
    font-size: 23px;
    font-weight: 750;
    margin: 28px 0 16px;
    color: #171717;
    letter-spacing: -.25px;
}

.category-card, .result-card {
    border: 1px solid #eee1d8;
    border-radius: 17px;
    overflow: hidden;
    background: #f7f3ef;
    margin-bottom: 8px;
    box-shadow: 0 1px 1px rgba(30,20,10,.02);
}
.category-card img {
    width: 100%;
    height: clamp(130px,13vw,190px);
    object-fit: cover;
    display: block;
}
.category-card-title {
    padding: 12px 13px;
    font-weight: 750;
    font-size: 14px;
    min-height: 45px;
    color: #171717;
}
.result-card { background: #ffffff; height: 100%; }
.result-card img {
    width: 100%;
    height: clamp(145px,13vw,180px);
    object-fit: cover;
    display: block;
}
.result-body { padding: 13px; }
.result-name {
    font-size: 16px; font-weight: 750; margin-bottom: 5px; color: #171717;
}
.result-category { font-size: 12px; color: #8a634a; margin-bottom: 8px; }
.result-description {
    font-size: 13px; color: #555; line-height: 1.5; min-height: 38px;
}

.stButton > button, .stLinkButton > a {
    border-radius: 24px !important;
    border: 1px solid #e3d2c5 !important;
    min-height: 42px;
    background: #ffffff !important;
    color: #171717 !important;
}
.stButton > button:hover, .stLinkButton > a:hover {
    border-color: #b79a84 !important;
    background: #faf7f4 !important;
}

/* ---------- Misc ---------- */

@media (max-width: 700px) {
    :root { --band-h: 126px; }
    .block-container { padding-left: 1rem !important; padding-right: 1rem !important; }
    .category-card img { height: 110px; }
    .stApp::before, .stApp::after { opacity: .75; }
}
</style>
""",
    unsafe_allow_html=True,
)


# ------------------------------------------------------------
# LOAD SCRAPED CSV DATA
# ------------------------------------------------------------
@st.cache_data
def load_data():
    cols = ["title", "url", "content", "content_status"]

    if not os.path.exists(DATA_FILE):
        return pd.DataFrame(columns=cols)

    data = pd.read_csv(DATA_FILE).fillna("")

    for col in cols:
        if col not in data.columns:
            data[col] = ""
        data[col] = data[col].astype(str)

    data = data[data["title"].str.strip().ne("")]
    data = data.drop_duplicates(subset=["url"], keep="first")

    return data.reset_index(drop=True)


# ------------------------------------------------------------
# HELPER FUNCTIONS
# ------------------------------------------------------------
def norm(value):
    """Convert text into lowercase searchable words."""
    text = str(value).lower().replace("'", "").replace("\u2019", "")
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def title_of(row):
    title = str(row.get("title", "")).strip()
    if title:
        return title
    return (
        str(row.get("url", "")).rstrip("/").split("/")[-1]
        .replace("-", " ").title()
    )


VALID_PATHS = [
    "/shops/", "/eat-and-drink/", "/restaurants/", "/food-and-drink/",
    "/services/", "/offers", "/events", "/whats-on", "/what-s-on",
    "/news",
]


def is_directory_page(row):
    title = norm(title_of(row))
    url = str(row.get("url", "")).lower()

    if any(norm(term) in title for term in NON_DIRECTORY_TERMS):
        return False

    if any(
        term in url
        for term in ["cookie", "privacy", "contact", "terms",
                     "accessibility", "sitemap"]
    ):
        return False

    return any(path in url for path in VALID_PATHS)


def main_category(row):
    url = str(row.get("url", "")).lower()
    title = norm(title_of(row))

    if any(p in url for p in ["/eat-and-drink/", "/restaurants/", "/food-and-drink/"]):
        return "Food & Drink"

    if any(p in url for p in ["/offers", "/events", "/whats-on", "/what-s-on"]):
        return "Offers & Events"

    if "/news" in url:
        return "News"

    if "/services/" in url or "/service/" in url:
        return "Services"

    if "/shops/" in url:
        return "Shops"

    if any(
        name in title
        for name in ["costa coffee", "wasabi", "chamber 9", "ikea restaurant"]
    ):
        return "Food & Drink"

    return "Shops"


def shop_categories(title):
    title_normalized = norm(title)
    for known_name, categories in KNOWN_SHOP_CATEGORIES.items():
        if norm(known_name) == title_normalized:
            return categories
    return ["Other"]


def _has_any(text, terms, exact=()):
    """True if a WORD in `text` starts with one of `terms` ('tea' no longer
    matches 'steak'). Terms listed in `exact` must match the whole word."""
    for word in text.split():
        for term in terms:
            if word == term or (term not in exact and word.startswith(term)):
                return True
    return False


def food_subcategory(title, content=""):
    text = norm(title + " " + content)
    if _has_any(text, ["costa", "coffee", "cafe", "caf", "espresso", "latte"]):
        return "Coffee"
    if _has_any(text, ["tea"], exact=["tea"]) or "teas" in text.split():
        return "Tea"
    if _has_any(text, ["juice", "smoothie"]):
        return "Juice"
    return "Food"


def service_subcategory(title, content=""):
    text = norm(title + " " + content)
    if _has_any(text, ["bank", "financial", "atm"], exact=["atm"]):
        return "Banking"
    if _has_any(text, ["mobile", "phone", "technology", "telecom"]):
        return "Mobile & Technology"
    if _has_any(text, ["health", "optical", "optician", "pharmacy", "wellness"]):
        return "Health & Optical"
    return "Community & Other Services"


def event_subcategory(title, content=""):
    text = norm(title + " " + content)
    if _has_any(text, ["offer", "discount", "sale", "promotion", "deal"]):
        return "Offers"
    if _has_any(text, ["event", "festival", "workshop", "celebration"]):
        return "Events"
    return "What's On"


def image_for(title, category):
    title_normalized = norm(title)

    for name, image_url in SHOP_IMAGES.items():
        if norm(name) == title_normalized:
            return image_url

    if category == "Food & Drink":
        return FOOD_IMAGES[food_subcategory(title)]
    if category == "Services":
        return SERVICE_IMAGES[service_subcategory(title)]
    if category in ("Offers & Events", "News"):
        return EVENT_IMAGES[event_subcategory(title)]

    return SHOP_CATEGORY_IMAGES.get(
        shop_categories(title)[0], SHOP_CATEGORY_IMAGES["Other"]
    )


def description_of(row):
    content = re.sub(r"\s+", " ", str(row.get("content", "")).strip())

    if not content:
        return "Explore this destination at Livat Hammersmith."

    content = re.sub(r"https?://\S+", "", content).strip()

    if len(content) > 135:
        content = content[:132].rsplit(" ", 1)[0] + "..."

    return content or "Explore this destination at Livat Hammersmith."


def get_page_url(row):
    url = str(row.get("url", "")).strip()
    if not url:
        return SITE_URL
    if url.startswith("http://") or url.startswith("https://"):
        return url
    return urljoin(SITE_URL + "/", url.lstrip("/"))


# ------------------------------------------------------------
# SEARCH
# ------------------------------------------------------------
def search_data(data, query, return_scores=False):
    """Rank pages by title first, then URL, then (longer queries) content."""
    if data.empty or not query.strip():
        return data.iloc[0:0].copy()

    q = norm(query)
    if not q:
        return data.iloc[0:0].copy()

    scored = data.copy()
    scored["_title"] = scored["title"].map(norm)
    scored["_url"] = scored["url"].map(norm)
    scored["_content"] = scored["content"].map(norm)
    scored["_score"] = 0

    pattern = re.escape(q)

    def has(series, text):
        """Short text (1-3 letters) must start a word: 'tea' no longer matches 'steak'."""
        if len(text.replace(" ", "")) <= 3:
            return series.str.contains(r"(?:^| )" + re.escape(text), na=False)
        return series.str.contains(re.escape(text), na=False)

    in_title = has(scored["_title"], q)
    scored.loc[in_title, "_score"] += 100

    # Titles that START with the query rank above mid-title matches.
    scored.loc[scored["_title"].str.startswith(q, na=False), "_score"] += 40

    scored.loc[has(scored["_url"], q), "_score"] += 15

    if len(q.replace(" ", "")) >= 3:
        scored.loc[has(scored["_content"], q), "_score"] += 2

    for term in q.split():
        if len(term) < 2:
            continue
        t = re.escape(term)
        scored.loc[has(scored["_title"], term), "_score"] += 8
        scored.loc[has(scored["_url"], term), "_score"] += 4

    results = scored[scored["_score"] > 0].copy()
    if results.empty:
        return data.iloc[0:0].copy()

    results = results.sort_values(by=["_score", "title"], ascending=[False, True])
    drop = ["_title", "_url", "_content"] + ([] if return_scores else ["_score"])
    return results.drop(columns=drop, errors="ignore")


# ------------------------------------------------------------
# AI SEARCH  (hybrid: semantic embeddings + TF-IDF + fuzzy)
# ------------------------------------------------------------
# 1. Semantic  - sentence embeddings (meaning): "buy trainers" -> JD Sports
# 2. TF-IDF    - word + character n-grams (importance + typo tolerance)
# 3. Fuzzy     - edit-distance similarity on the title
# Each part is optional: whatever is installed is used, the rest is skipped.
#   pip install scikit-learn rapidfuzz sentence-transformers
try:
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.metrics.pairwise import cosine_similarity
    HAS_SKLEARN = True
except ImportError:
    HAS_SKLEARN = False

try:
    from rapidfuzz import fuzz as _rf_fuzz
except ImportError:
    _rf_fuzz = None


CACHE_DIR = ".ai_cache"


def page_text(row):
    content = re.sub(r"\s+", " ", str(row.get("content", ""))).strip()[:500]
    return f"{title_of(row)}. {main_category(row)}. {content}"


# ---- Background model warm-up -------------------------------------------
# Importing the AI library and loading the model is the slow part (it can
# take minutes on a cold start). We start it in a background thread as soon
# as the app opens, so it is usually ready before anyone clicks Smart search.
# The state is shared by every browser tab/session on the server.
@st.cache_resource
def ai_state():
    return {
        "lock": threading.Lock(),
        "started": False,
        "ready": False,
        "failed": False,
        "encode": None,
        "model_name": "",
        "doc_emb": None,
        "key": None,
    }


def _build_encoder():
    """Prefer fastembed (ONNX, light and fast to load); fall back to
    sentence-transformers. Returns (encode_function, model_name)."""
    try:
        from fastembed import TextEmbedding

        model = TextEmbedding("BAAI/bge-small-en-v1.5")

        def encode(texts):
            vecs = np.array(list(model.embed(list(texts))), dtype="float32")
            norms = np.clip(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-9, None)
            return vecs / norms

        return encode, "bge-small-en-v1.5"
    except Exception:
        pass

    try:
        from sentence_transformers import SentenceTransformer

        model = SentenceTransformer("all-MiniLM-L6-v2")

        def encode(texts):
            return np.asarray(
                model.encode(
                    list(texts), normalize_embeddings=True, show_progress_bar=False
                ),
                dtype="float32",
            )

        return encode, "all-MiniLM-L6-v2"
    except Exception:
        return None, ""


def _warmup_worker(state, texts, key):
    try:
        encode, name = _build_encoder()
        if encode is None:
            state["failed"] = True
            return

        # Page embeddings are saved to disk so restarts don't recompute them.
        cache_file = os.path.join(CACHE_DIR, f"emb_{name}_{key}.npy")
        emb = None
        if os.path.exists(cache_file):
            try:
                emb = np.load(cache_file)
            except Exception:
                emb = None

        if emb is None or len(emb) != len(texts):
            emb = encode(texts)
            try:
                os.makedirs(CACHE_DIR, exist_ok=True)
                np.save(cache_file, emb)
            except Exception:
                pass

        state["encode"] = encode
        state["model_name"] = name
        state["doc_emb"] = emb
        state["key"] = key
        state["ready"] = True
    except Exception:
        state["failed"] = True


def texts_key(texts):
    return hashlib.md5("\n".join(texts).encode("utf-8")).hexdigest()[:12]


def start_warmup(texts):
    """Start loading the AI model in the background (only once)."""
    state = ai_state()
    with state["lock"]:
        if state["started"]:
            return
        state["started"] = True
    threading.Thread(
        target=_warmup_worker,
        args=(state, tuple(texts), texts_key(texts)),
        daemon=True,
    ).start()


@st.cache_resource(show_spinner=False)
def build_tfidf_index(texts):
    """Fast classic-ML index (builds in milliseconds for a small site)."""
    index = {"word": None, "char": None, "wm": None, "cm": None}
    if HAS_SKLEARN:
        index["word"] = TfidfVectorizer(
            stop_words="english", ngram_range=(1, 2), sublinear_tf=True
        )
        index["wm"] = index["word"].fit_transform(texts)
        index["char"] = TfidfVectorizer(
            analyzer="char_wb", ngram_range=(2, 4), sublinear_tf=True
        )
        index["cm"] = index["char"].fit_transform(texts)
    return index


def _fuzzy_score(query, title):
    q, t = norm(query), norm(title)
    if _rf_fuzz is not None:
        return _rf_fuzz.WRatio(q, t) / 100.0
    return SequenceMatcher(None, q, t).ratio()


def _unit(values):
    top = max(values) if len(values) else 0
    return [v / top if top > 0 else 0.0 for v in values]


def ai_search(frame, query, limit=24):
    """Return (results_dataframe, note, pending).

    pending=True means the semantic model is still loading: results are
    already shown using TF-IDF + fuzzy matching and will upgrade
    automatically once the model is ready.
    """
    if frame.empty or not query.strip():
        return frame.iloc[0:0].copy(), "", False

    frame = frame.reset_index(drop=True)
    texts = tuple(page_text(row) for _, row in frame.iterrows())
    state = ai_state()
    start_warmup(texts)  # no-op if already started

    # Very short queries (1-2 letters) are a "starts with" filter, not a
    # meaning search: "c" -> only names starting with C, "co" -> "co...".
    q_short = norm(query)
    if 0 < len(q_short.replace(" ", "")) <= 2:
        names = frame["title"].map(norm)
        starts = names.str.startswith(q_short)
        word_starts = names.map(
            lambda name: any(w.startswith(q_short) for w in name.split())
        )
        matched = frame[word_starts].copy()
        matched["_first"] = (~starts[word_starts]).astype(int)  # name-start first
        matched = matched.sort_values(["_first", "title"]).drop(columns=["_first"])
        return (
            matched.head(limit),
            f'Showing pages whose name starts with "{query.strip()}".',
            False,
        )

    parts, weights, used = [], [], []
    pending = False

    # 1) Semantic embeddings (only if the model is ready)
    if state["ready"] and state["doc_emb"] is not None and state["key"] == texts_key(texts):
        qv = state["encode"]([query])[0]
        sims = (state["doc_emb"] @ qv).clip(min=0)
        parts.append(_unit(list(sims)))
        weights.append(0.5)
        used.append("semantic embeddings")
    elif not state["failed"] and not state["ready"]:
        pending = True

    # 2) TF-IDF (instant)
    index = build_tfidf_index(texts)
    if index["wm"] is not None:
        word_sim = cosine_similarity(index["word"].transform([query]), index["wm"])[0]
        char_sim = cosine_similarity(index["char"].transform([query]), index["cm"])[0]
        parts.append(_unit(list(0.6 * word_sim + 0.4 * char_sim)))
        weights.append(0.3)
        used.append("TF-IDF")

    # 3) Fuzzy title match (instant)
    parts.append(_unit([_fuzzy_score(query, title_of(r)) for _, r in frame.iterrows()]))
    weights.append(0.2)
    used.append("fuzzy matching")

    total = sum(weights)
    final = [
        sum(w * part[i] for w, part in zip(weights, parts)) / total
        for i in range(len(frame))
    ]

    ranked = frame.assign(_ai=final).sort_values("_ai", ascending=False)
    ranked = ranked[ranked["_ai"] > 0.15].head(limit)

    note = "Ranked using " + " + ".join(used) + "."
    return ranked.drop(columns=["_ai"]), note, pending


@st.fragment(run_every=2)
def wait_for_ai_model():
    """While the model loads, check every 2 s and refresh when it is ready."""
    state = ai_state()
    if state["ready"] or state["failed"]:
        st.rerun()
    st.info("AI model is warming up. Showing quick results; they upgrade automatically.")


# ------------------------------------------------------------
# SEARCH SUGGESTIONS PIPELINE
# Runs when the primary search has no (or only weak) results.
#   Tier 1  fuzzy / phonetic name match       -> SPELLING_CORRECTION
#   Tier 2  synonym + category / cuisine      -> SIMILAR_CATEGORY
#   Tier 3  relaxed partial match on terms    -> PARTIAL_MATCH
#   Tier 4  popular (by logged clicks)        -> POPULAR / FEATURED
# Stops as soon as enough suggestions (default 5) are found.
# ------------------------------------------------------------
SYNONYM_GROUPS = [
    {"trainers", "sneakers", "shoes", "footwear", "boots"},
    {"coffee", "cafe", "espresso", "latte", "tea"},
    {"sushi", "japanese", "asian", "ramen", "noodles"},
    {"pizza", "italian", "pasta"},
    {"burger", "burgers", "grill", "fastfood"},
    {"restaurant", "food", "dining", "eat", "lunch", "dinner"},
    {"glasses", "optician", "opticians", "eyewear", "optical"},
    {"phone", "mobile", "electronics", "telecom"},
    {"bank", "banking", "atm", "financial"},
    {"clothes", "clothing", "fashion", "apparel"},
    {"supermarket", "grocery", "groceries"},
    {"chemist", "pharmacy"},
    {"gym", "fitness", "sport", "sports"},
    {"perfume", "fragrance", "perfumery"},
    {"furniture", "home", "decor", "kitchen"},
]
SYNONYM_MAP = {}
for _group in SYNONYM_GROUPS:
    for _word in _group:
        SYNONYM_MAP.setdefault(_word, set()).update(_group - {_word})

# Well-known brands that may NOT be on our site, mapped to the kind of place
# they are. Searching "starbucks" then falls back to our coffee shops, and
# "nike" / "adidas" to our sports and footwear shops (never a blank page).
# Format: brand -> (friendly label, category words used to find similar shops)
BRAND_CATEGORIES = {}


def _register_brands(label, terms, *brands):
    for brand in brands:
        BRAND_CATEGORIES[norm(brand)] = (label, list(terms))


_register_brands("coffee shops", ["coffee", "cafe"],
                 "starbucks", "costa", "caffe nero", "nero", "pret", "pret a manger",
                 "tim hortons", "dunkin", "dunkin donuts", "gail's", "greggs")
_register_brands("sports shops", ["sport", "sports", "trainers", "sportswear"],
                 "nike", "adidas", "puma", "reebok", "under armour", "new balance",
                 "asics", "fila", "umbro", "decathlon", "sports direct", "jd")
_register_brands("footwear shops", ["footwear", "shoes", "trainers"],
                 "converse", "vans", "skechers", "dr martens", "timberland",
                 "schuh", "office", "clarks", "birkenstock")
_register_brands("burger restaurants", ["burger", "restaurant"],
                 "mcdonalds", "mcdonald's", "burger king", "five guys", "shake shack")
_register_brands("pizza restaurants", ["pizza", "italian", "restaurant"],
                 "pizza hut", "dominos", "domino's", "papa johns", "pizza express")
_register_brands("restaurants", ["restaurant", "food"],
                 "kfc", "subway", "nandos", "nando's", "wagamama", "pizzaexpress",
                 "wetherspoons", "five guys")
_register_brands("sushi restaurants", ["sushi", "japanese"],
                 "yo sushi", "itsu", "wasabi", "sushi")
_register_brands("fashion shops", ["fashion", "clothes"],
                 "zara", "gap", "uniqlo", "next", "topshop", "river island", "asos",
                 "mango", "marks and spencer", "m&s", "h&m", "primark")
_register_brands("phone and electronics shops", ["phone", "mobile", "electronics"],
                 "apple", "samsung", "vodafone", "o2", "ee", "three", "currys",
                 "carphone warehouse")
_register_brands("pharmacies and opticians", ["pharmacy", "optician", "glasses"],
                 "boots", "superdrug", "vision express", "specsavers")
_register_brands("supermarkets", ["grocery", "supermarket"],
                 "tesco", "asda", "aldi", "waitrose", "morrisons", "lidl",
                 "sainsburys", "sainsbury's", "co op")
_register_brands("banks", ["bank", "banking"],
                 "barclays", "hsbc", "lloyds", "santander", "natwest", "monzo",
                 "halifax", "metro bank")


# Generic words -> the kind of place they mean in OUR database. Searching
# "pizza" or "burger" shows the food section, "menswear" / "womenswear" /
# "childrens clothes" show the clothing shops, "tea" shows coffee shops/cafes.
_register_brands('clothing shops', ['fashion', 'womenswear', 'menswear', 'childrenswear', 'clothes'],
    'menswear', 'mens wear', 'mens clothes', 'mens clothing', 'mensware', 'men clothes', 'gents', 'womenswear', 'womens wear', 'womens clothes', 'womens clothing', 'womensware', 'women clothes', 'ladies', 'ladieswear', 'dress', 'dresses', 'skirt', 'skirts', 'childrenswear', 'childrens wear', 'childrens clothes', 'childrens clothing', 'childrens cloths', 'childernswear', 'childerns clothes', 'childerns cloths', 'childernscloths', 'childrenscloths', 'childern clothes', 'kids clothes', 'kids clothing', 'kidswear', 'kids wear', 'kids', 'children', 'baby clothes', 'boys', 'girls', 'clothes', 'clothing', 'clothings', 'cloths', 'cloth', 'fashion', 'apparel', 'outfit', 'outfits', 'jeans', 'shirt', 'shirts', 'tshirt', 'jacket', 'jackets', 'trousers', 'coat', 'coats')
_register_brands('restaurants and food', ['food', 'restaurant'],
    'pizza', 'pizzas', 'burger', 'burgers', 'buger', 'burgr', 'food', 'restaurant', 'restaurants', 'eat', 'eating', 'lunch', 'dinner', 'breakfast', 'brunch', 'dessert', 'desserts', 'cake', 'cakes', 'ice cream', 'sandwich', 'sandwiches', 'chicken', 'steak', 'pasta', 'noodles', 'curry', 'kebab', 'fish and chips', 'salad', 'snack', 'snacks', 'takeaway', 'cocktail', 'cocktails', 'bar')
_register_brands('coffee shops and cafes', ['coffee', 'cafe', 'tea'],
    'tea', 'teas', 'chai', 'matcha', 'latte', 'cappuccino', 'espresso', 'hot drink', 'hot drinks', 'bubble tea', 'cafe', 'cafes', 'coffee', 'coffees', 'caffeine', 'bakery', 'pastry', 'pastries')
_register_brands('footwear shops', ['footwear', 'shoes', 'trainers'],
    'shoes', 'shoe', 'trainers', 'sneakers', 'footwear', 'boots', 'sandals', 'heels', 'slippers')
_register_brands('sports shops', ['sport', 'sports', 'trainers', 'sportswear'],
    'sport', 'sports', 'sportswear', 'gym', 'fitness', 'football', 'running', 'yoga', 'workout')
_register_brands('phone and electronics shops', ['electronic', 'phone', 'mobile'],
    'phone', 'phones', 'mobile', 'mobiles', 'electronics', 'electronic', 'laptop', 'headphones', 'tv', 'charger', 'sim', 'broadband')
_register_brands('banks', ['bank', 'banking'],
    'bank', 'banks', 'atm', 'money', 'loan', 'mortgage', 'savings', 'account')
_register_brands('supermarkets', ['grocery', 'supermarket'],
    'grocery', 'groceries', 'supermarket', 'supermarkets', 'vegetables', 'fruit', 'milk', 'bread')
_register_brands('opticians and pharmacies', ['pharmacy', 'optometry', 'optician', 'glasses'],
    'glasses', 'eye test', 'optician', 'opticians', 'contact lenses', 'pharmacy', 'chemist', 'medicine')
_register_brands('perfume shops', ['perfumery', 'perfume', 'fragrance'],
    'perfume', 'perfumes', 'fragrance', 'fragrances', 'aftershave', 'cologne')
_register_brands('home and furniture shops', ['home', 'decor', 'furniture'],
    'furniture', 'sofa', 'bed', 'beds', 'kitchen', 'home', 'homeware', 'decor', 'decoration', 'lamp')
_register_brands('accessories and watches', ['accessories', 'watches'],
    'watch', 'watches', 'jewellery', 'jewelry', 'accessories', 'bag', 'bags', 'handbag', 'sunglasses')


def brand_match(query):
    """Exact match: (label, category_terms) if the query names a known brand/word."""
    padded = f" {norm(query)} "
    best = None
    for brand in BRAND_CATEGORIES:
        if brand and f" {brand} " in padded and (best is None or len(brand) > len(best)):
            best = brand
    return BRAND_CATEGORIES[best] if best else None


def intent_match(query):
    """Like brand_match, but also tolerates typos ("mensware", "burgr")."""
    exact = brand_match(query)
    if exact:
        return exact
    keys = [k for k in BRAND_CATEGORIES if " " not in k and len(k) >= 4]
    for token in norm(query).split():
        if len(token) < 4:
            continue
        close = get_close_matches(token, keys, n=1, cutoff=0.8)
        if close:
            return BRAND_CATEGORIES[close[0]]
    return None


REASON_LABELS = {
    "SPELLING_CORRECTION": "Similar spelling",
    "SIMILAR_CATEGORY": "Similar category",
    "PARTIAL_MATCH": "Related match",
    "POPULAR": "Popular",
    "FEATURED": "Featured",
    "NEARBY": "Nearby",
}


def soundex(word):
    """Classic phonetic code: 'costa' and 'kosta' get the same code."""
    word = re.sub(r"[^a-z]", "", str(word).lower())
    if not word:
        return ""
    codes = {}
    for letters, digit in (("bfpv", "1"), ("cgjkqsxz", "2"), ("dt", "3"),
                           ("l", "4"), ("mn", "5"), ("r", "6")):
        for letter in letters:
            codes[letter] = digit
    first, last, out = word[0].upper(), codes.get(word[0], ""), ""
    for ch in word[1:]:
        digit = codes.get(ch, "")
        if digit and digit != last:
            out += digit
        if ch not in "hw":
            last = digit
    return (first + out + "000")[:4]


def _similarity(a, b):
    return SequenceMatcher(None, a, b).ratio()


def _truthy(value):
    """Interpret common CSV boolean values safely."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "active", "available"}


def is_active(row):
    """Reject inactive pages and any explicitly inactive/unserviceable listing."""
    title = str(row.get("title", "")).strip()
    status = str(row.get("content_status", "")).strip().lower()
    if not title or status in SUGGESTIONS_CONFIG["inactive_statuses"]:
        return False

    active_columns = ("is_active", "active")
    serviceable_columns = ("serviceable", "is_serviceable", "is_available")

    for column in active_columns:
        if column in row.index and str(row.get(column, "")).strip():
            if not _truthy(row.get(column)):
                return False

    for column in serviceable_columns:
        if column in row.index and str(row.get(column, "")).strip():
            if not _truthy(row.get(column)):
                return False

    return True


def _user_coordinates():
    """Return configured visitor coordinates, or None when not configured."""
    try:
        lat = float(SUGGESTIONS_CONFIG["user_lat"])
        lon = float(SUGGESTIONS_CONFIG["user_lon"])
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon
    except (TypeError, ValueError):
        pass
    return None


def _row_coordinates(row):
    """Read common latitude/longitude column names from the source CSV."""
    lat_value = next(
        (row.get(c) for c in ("latitude", "lat", "location_lat") if c in row.index),
        None,
    )
    lon_value = next(
        (row.get(c) for c in ("longitude", "lon", "lng", "location_lon") if c in row.index),
        None,
    )
    try:
        lat, lon = float(lat_value), float(lon_value)
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon
    except (TypeError, ValueError):
        pass
    return None


def _distance_km(a, b):
    """Haversine distance between two latitude/longitude pairs."""
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    value = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    )
    return 6371.0 * 2 * math.asin(math.sqrt(value))


def page_labels(row):
    """Category words for a page (e.g. 'shops footwear menswear')."""
    category = main_category(row)
    title = title_of(row)
    labels = [category.lower()]
    if category == "Shops":
        labels += [c.lower() for c in shop_categories(title)]
    elif category == "Food & Drink":
        labels.append(food_subcategory(title, str(row.get("content", ""))).lower())
    return norm(" ".join(labels))


def _candidate_rows(directory):
    rows = []
    for _, row in directory.iterrows():
        if main_category(row) in SUGGESTIONS_CONFIG["categories"] and is_active(row):
            rows.append(row)
    return rows


def _query_terms(query, min_len=3):
    return [w for w in norm(query).split() if len(w) >= min_len]


def _spelling_sim(a, b):
    """Similarity, but short words must match almost exactly."""
    score = _similarity(a, b)
    needed = 0.85 if min(len(a), len(b)) <= 4 else SUGGESTIONS_CONFIG["fuzzy_min"]
    return score if score >= needed else 0.0


def _tier_spelling(rows, query):
    qfull = norm(query)
    qwords = _query_terms(query)
    scored = []
    for i, row in enumerate(rows):
        title = norm(title_of(row))
        if title == qfull:
            continue
        twords = title.split()
        best = _spelling_sim(qfull, title)
        for qw in qwords:
            for tw in twords:
                best = max(best, _spelling_sim(qw, tw))
        phonetic = any(
            len(tw) >= 3 and soundex(qw) == soundex(tw)
            for qw in qwords for tw in twords
        )
        if best >= SUGGESTIONS_CONFIG["fuzzy_min"] or phonetic:
            scored.append((max(best, 0.75 if phonetic else 0.0), i))
    scored.sort(key=lambda x: (-x[0], title_of(rows[x[1]])))
    return scored


def _expand(terms):
    expanded = set(terms)
    for term in terms:
        for key in (term, term.rstrip("s")):
            expanded |= SYNONYM_MAP.get(key, set())
    return expanded


def _word_start(text, term):
    """True if some word in `text` starts with `term` ('tea' matches 'tea', not 'steak')."""
    return any(word.startswith(term) for word in text.split())


def _tier_category(rows, query):
    terms = _query_terms(query)
    brand = intent_match(query)
    if brand:
        terms = terms + list(brand[1])
    expanded = _expand(terms)
    if not expanded:
        return []
    scored = []
    for i, row in enumerate(rows):
        title = norm(title_of(row))
        labels = page_labels(row)
        content = norm(str(row.get("content", ""))[:300])
        score = 0
        for term in expanded:
            if _word_start(title, term):
                score += 3
            if _word_start(labels, term):
                score += 2
            if _word_start(content, term):
                score += 1
        if score:
            scored.append((score, i))
    scored.sort(key=lambda x: (-x[0], title_of(rows[x[1]])))
    return scored


def _tier_partial(rows, query):
    terms = _query_terms(query, min_len=2)
    scored = []
    for i, row in enumerate(rows):
        title = norm(title_of(row))
        twords = title.split()
        content = norm(str(row.get("content", ""))[:300])
        score = 0
        for term in terms:
            stem = term[: max(3, len(term) - 1)]
            if any(w.startswith(stem) for w in twords):
                score += 2
            elif _word_start(content, stem):
                score += 1
        if score:
            scored.append((score, i))
    scored.sort(key=lambda x: (-x[0], title_of(rows[x[1]])))
    return scored


def _tier_nearby(rows):
    """Rank nearby shops/restaurants when both visitor and listing coordinates exist."""
    origin = _user_coordinates()
    if origin is None:
        return []
    radius = max(0.1, SUGGESTIONS_CONFIG["nearby_radius_km"])
    scored = []
    for i, row in enumerate(rows):
        coords = _row_coordinates(row)
        if coords is None:
            continue
        distance = _distance_km(origin, coords)
        if distance <= radius:
            scored.append((distance, i))
    scored.sort(key=lambda item: (item[0], title_of(rows[item[1]])))
    return scored


def _make_item(row, reason, tier):
    return {
        "title": title_of(row),
        "url": get_page_url(row),
        "category": main_category(row),
        "description": description_of(row),
        "reason": reason,
        "tier": tier,
    }


def build_suggestions(directory, query, exclude_urls=(), allow_fallback=True):
    """Return (items, corrected_query, tiers_used)."""
    limit = SUGGESTIONS_CONFIG["limit"]
    rows = _candidate_rows(directory)
    seen = set(exclude_urls)
    items, tiers_used, corrected = [], [], None

    def add(candidates, reason, tier):
        added = False
        for _, idx in candidates:
            if len(items) >= limit:
                break
            item = _make_item(rows[idx], reason, tier)
            if item["url"] in seen:
                continue
            seen.add(item["url"])
            items.append(item)
            added = True
        if added:
            tiers_used.append(tier)

    # Tier 1: typos and spelling variants (skipped for a known brand name,
    # e.g. "nike" is not a misspelling of "ikea")
    spelling = [] if brand_match(query) else _tier_spelling(rows, query)
    if spelling and spelling[0][0] >= SUGGESTIONS_CONFIG["corrected_min"]:
        corrected = title_of(rows[spelling[0][1]])
    add(spelling, "SPELLING_CORRECTION", 1)

    # Tier 2: synonyms, category, cuisine
    if len(items) < limit:
        add(_tier_category(rows, query), "SIMILAR_CATEGORY", 2)

    # Tier 3: relaxed partial match
    if len(items) < limit:
        add(_tier_partial(rows, query), "PARTIAL_MATCH", 3)

    # Tier 4: nearby listings (only when coordinates are available).
    if len(items) < limit:
        add(_tier_nearby(rows), "NEARBY", 4)

    # Tier 5: popular by real suggestion click-through counts.
    if allow_fallback and len(items) < limit and (
        not items or SUGGESTIONS_CONFIG["pad_with_popular"]
    ):
        counts = click_counts()
        ranked = sorted(
            range(len(rows)),
            key=lambda i: (-counts.get(get_page_url(rows[i]), 0), title_of(rows[i])),
        )
        popular = [(0, i) for i in ranked if counts.get(get_page_url(rows[i]), 0) > 0]
        if popular:
            add(popular, "POPULAR", 5)

        # Final fallback: eligible directory pages, clearly labelled Featured.
        if len(items) < limit:
            add([(0, i) for i in ranked], "FEATURED", 6)

    return items, corrected, tiers_used


def search_with_suggestions(directory, query):
    """One response: primary results + a `suggestions` object
    {triggered, correctedQuery, items}."""
    results = search_data(directory, query, return_scores=True)
    top_score = float(results["_score"].max()) if not results.empty else 0.0
    cfg = SUGGESTIONS_CONFIG

    triggered = cfg["enabled"] and (
        len(results) < cfg["min_results"] or top_score < cfg["min_top_score"]
    )

    brand = intent_match(query)
    category_hint = brand[0] if brand else None
    suggestions = {
        "triggered": False,
        "correctedQuery": None,
        "categoryHint": category_hint,
        "items": [],
    }
    tiers_used = []
    if triggered:
        # Weak primary results are hidden when we know what was meant, so they
        # may still be suggested; strong ones are never repeated.
        weak_with_hint = bool(category_hint) and top_score < cfg["min_top_score"]
        items, corrected, tiers_used = build_suggestions(
            directory,
            query,
            exclude_urls=set() if weak_with_hint else set(results["url"]),
            allow_fallback=True,  # pad remaining slots after relevant tiers
        )
        suggestions = {
            "triggered": True,
            "correctedQuery": corrected,
            "categoryHint": category_hint,
            "items": items,
        }

    return {
        "query": query,
        "results": results.drop(columns=["_score"], errors="ignore"),
        "resultCount": len(results),
        "topScore": top_score,
        "tiersUsed": tiers_used,
        "suggestions": suggestions,
    }


def suggestions_payload(response):
    """Convert the search result into a JSON-serializable API response."""
    results = response.get("results")
    if isinstance(results, pd.DataFrame):
        results = results.to_dict(orient="records")
    return {
        "query": response.get("query", ""),
        "resultCount": int(response.get("resultCount", 0)),
        "topScore": float(response.get("topScore", 0.0)),
        "tiersUsed": list(response.get("tiersUsed", [])),
        "suggestions": {
            "triggered": bool(response.get("suggestions", {}).get("triggered", False)),
            "correctedQuery": response.get("suggestions", {}).get("correctedQuery"),
            "categoryHint": response.get("suggestions", {}).get("categoryHint"),
            "items": list(response.get("suggestions", {}).get("items", [])),
        },
        "results": results or [],
    }


# ------------------------------------------------------------
# SESSION STATE
# ------------------------------------------------------------
data = load_data()

if "selected_category" not in st.session_state:
    st.session_state.selected_category = ""

if "selected_subcategory" not in st.session_state:
    st.session_state.selected_subcategory = ""


def select_category(category):
    st.session_state.selected_category = category
    st.session_state.selected_subcategory = ""


def select_subcategory(category, subcategory):
    st.session_state.selected_category = category
    st.session_state.selected_subcategory = subcategory


# ------------------------------------------------------------
# DIRECTORY PAGES
# ------------------------------------------------------------
directory = (
    data[data.apply(is_directory_page, axis=1)].copy()
    if not data.empty
    else data.copy()
)


# Start loading the AI model in the background right away
start_warmup(
    tuple(page_text(r) for _, r in directory.reset_index(drop=True).iterrows())
)


# ------------------------------------------------------------
# LIVE SEARCH (header band + search bar + suggestions)
# ------------------------------------------------------------
# Everything is drawn inside one small embedded widget so that
# suggestions can update on every keystroke (st.text_input only
# updates on Enter). The widget filters the scraped data in the
# browser, expands over the page while open, and dims the page.
SEARCH_WIDGET = """
<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="color-scheme" content="light">
<style>
@import url('https://fonts.googleapis.com/css2?family=Poppins:wght@400;600&display=swap');
:root { color-scheme: light; }
* { box-sizing: border-box; }
html, body {
    margin: 0; padding: 0; background: transparent;
    font-family: 'Poppins', 'Segoe UI', Arial, sans-serif;
    color: #171717; overflow: hidden;
}
#dim {
    position: fixed; inset: 0; background: rgba(0,0,0,.38);
    display: none;
}
body.open #dim { display: block; }

#band { position: relative; background: transparent; min-height: 76px; }
body.open #band {
    background: #f7f3ef; min-height: 104px;
    border-radius: 0 0 22px 22px;
    box-shadow: 0 10px 30px rgba(0,0,0,.14);
}

/* Closed: small yellow pill in the top-right corner */
#box {
    margin: 15px auto; width: min(420px, calc(100% - 48px));
    background: #ffdf00; border: 1px solid #ffdf00; border-radius: 28px;
    overflow: hidden;
}
body:not(.open) #box { height: 46px; }
#q::placeholder { color: #5c5200; }
/* Open: wide white search with dropdown */
body.open #box {
    margin: 28px auto; width: min(1000px, calc(100% - 180px));
    background: #fff; border-color: #e3d8cf;
}
body.open #q::placeholder { color: #8d8d8d; }
#row { position: relative; height: 46px; display: flex; align-items: center; }
#q {
    flex: 1; height: 46px; border: 0; outline: 0; background: transparent;
    padding: 0 130px 0 26px; font: inherit; font-size: 15px; color: #171717;
}
#q::placeholder { color: #8d8d8d; }
#clear {
    position: absolute; right: 62px; top: 11px; width: 24px; height: 24px;
    border: 0; background: transparent; cursor: pointer; padding: 0; display: none;
}
body.open.has-q #clear { display: block; }
#sep { position: absolute; right: 52px; top: 13px; height: 20px; border-left: 1px solid #cfc6bd; }
#go {
    position: absolute; right: 18px; top: 13px; width: 20px; height: 20px;
    border: 0; background: transparent; padding: 0; cursor: pointer;
}
#list { display: none; margin: 0 27px; border-top: 1px solid #d9cfc6; padding: 8px 0 14px; }
body.open.has-q #list { display: block; }
.item {
    display: block; padding: 10px 6px; text-decoration: none; color: #171717;
    font-size: 17px; line-height: 1.35; border-radius: 10px; cursor: pointer;
}
.item:hover, .item.active { background: #f6f2ee; }
.item.smart { border-top: 1px solid #e8dfd6; border-radius: 0 0 10px 10px; margin-top: 6px; }
.item b { font-weight: 600; letter-spacing: -.1px; color: #3a3a3a; }
.item span { font-size: 12px; color: #444; margin-left: 5px; font-weight: 400; }
.empty { padding: 14px 6px; font-size: 14px; color: #777; }

#close {
    position: absolute; right: 3%; top: 36px; width: 64px; height: 64px;
    border-radius: 50%; border: 0; background: #fff; cursor: pointer;
    box-shadow: 0 2px 8px rgba(0,0,0,.12); display: none;
}
body.open #close { display: block; }

@media (max-width: 700px) {
    #box { margin: 15px 12px; width: auto; }
    body.open #box { margin: 58px 16px 16px 16px; width: auto; }
    body.open #band { min-height: 126px; }
    #close { right: 12px; top: 8px; width: 42px; height: 42px; }
    .item { font-size: 15px; }
}
</style>
</head>
<body>
<div id="dim"></div>
<div id="band">
    <div id="box">
        <div id="row">
            <input id="q" type="text" autocomplete="off" spellcheck="false"
                   placeholder="What are you looking for?" aria-label="Search">
            <button id="clear" aria-label="Clear" title="Clear">
                <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="#444" stroke-width="2.6" stroke-linecap="round"><line x1="5" y1="5" x2="19" y2="19"/><line x1="19" y1="5" x2="5" y2="19"/></svg>
            </button>
            <span id="sep"></span>
            <button id="go" aria-label="Search">
                <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="#333" stroke-width="2.8" stroke-linecap="round"><circle cx="10.5" cy="10.5" r="6.5"/><line x1="15.5" y1="15.5" x2="21" y2="21"/></svg>
            </button>
        </div>
        <div id="list"></div>
    </div>
    <button id="close" aria-label="Close search">
        <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="#333" stroke-width="3.2" stroke-linecap="round"><line x1="5" y1="5" x2="19" y2="19"/><line x1="19" y1="5" x2="5" y2="19"/></svg>
    </button>
</div>

<script>
const DATA = __DATA__;
const BRANDS = __BRANDS__;
const SYN = __SYN__;
const frame = window.frameElement;
const q = document.getElementById('q');
const list = document.getElementById('list');
let shown = [];
let active = -1;

const norm = s => String(s).toLowerCase().replace(/['\u2019]/g, '').replace(/[^a-z0-9]+/g, ' ').trim();
// short queries (1-3 letters) match the START of words, not the middle (tea != steak)
const hasText = (hay, t) => t.length <= 3 ? hay.split(' ').some(w => w.startsWith(t)) : hay.includes(t);
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

DATA.forEach(r => { r._t = norm(r.t); r._u = norm(r.u); r._x = norm(r.x); r._l = norm(r.l || ''); });

function closedH() { return 76; }

function setFrame(open) {
    if (!frame) return;
    let pw = window.innerWidth;
    try { pw = window.parent.innerWidth; } catch (e) {}
    const mobile = pw < 700;
    let left = 0, width = pw;
    if (!open) {
        if (mobile) { left = 130; width = Math.max(pw - 130, 200); }
        else { width = Math.min(480, pw); left = Math.round((pw - width) / 2); }
    }
    Object.assign(frame.style, {
        position: 'fixed', top: '0', left: left + 'px', width: width + 'px',
        transform: 'none', border: '0', zIndex: '1000000',
        background: 'transparent',
        height: open ? '100vh' : closedH() + 'px'
    });
}

function setOpen(open) {
    document.body.classList.toggle('open', open);
    setFrame(open);
}

function lev(a, b) {
    const m = a.length, n = b.length;
    let prev = Array.from({length: n + 1}, (_, j) => j);
    for (let i = 1; i <= m; i++) {
        const cur = [i];
        for (let j = 1; j <= n; j++) {
            cur[j] = Math.min(prev[j] + 1, cur[j - 1] + 1,
                              prev[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
        }
        prev = cur;
    }
    return prev[n];
}

// Typo tolerance: "specsaver", "foot lokcer", "ikia" still match
function fuzzy(r, terms) {
    let n = 0;
    const words = r._t.split(' ');
    for (const t of terms) {
        if (t.length < 3) continue;
        let best = 0;
        for (const w of words) {
            if (Math.abs(w.length - t.length) > 2) continue;
            const sim = 1 - lev(t, w) / Math.max(t.length, w.length);
            if (sim > best) best = sim;
        }
        if (best >= 0.7) n += Math.round(25 * best);
    }
    return n;
}

function queryUrl() {
    let base = location.href;
    try { base = window.parent.location.href; } catch (e) {}
    return base.split('?')[0] + '?q=' + encodeURIComponent(q.value.trim());
}

function smartUrl() {
    let base = location.href;
    try { base = window.parent.location.href; } catch (e) {}
    return base.split('?')[0] + '?ai=' + encodeURIComponent(q.value.trim());
}

function score(r, s, terms) {
    let n = 0;
    if (hasText(r._t, s)) n += 100;
    if (r._t.startsWith(s)) n += 40;
    if (r._t.split(' ').some(w => w.startsWith(s))) n += 30;
    if (hasText(r._u, s)) n += 15;
    if (s.replace(/ /g, '').length >= 3 && r._x.includes(s)) n += 2;
    for (const t of terms) {
        if (t.length < 2) continue;
        if (hasText(r._t, t)) n += 8;
        if (hasText(r._u, t)) n += 4;
    }
    if (n === 0) n += fuzzy(r, terms);
    return n;
}

const wordStart = (hay, t) => hay.split(' ').some(w => w.startsWith(t));

function brandOf(s) {
    const padded = ' ' + s + ' ';
    let best = null;
    for (const b in BRANDS) {
        if (b && padded.includes(' ' + b + ' ') && (best === null || b.length > best.length)) best = b;
    }
    return best === null ? null : BRANDS[best];
}

// like brandOf, but tolerates typos ("mensware", "burgr")
function intentOf(s) {
    const exact = brandOf(s);
    if (exact) return exact;
    const keys = Object.keys(BRANDS).filter(k => k.indexOf(' ') === -1 && k.length >= 4);
    for (const token of s.split(' ')) {
        if (token.length < 4) continue;
        let best = null, bestSim = 0;
        for (const k of keys) {
            if (Math.abs(k.length - token.length) > 2) continue;
            const sim = 1 - lev(token, k) / Math.max(token.length, k.length);
            if (sim > bestSim) { bestSim = sim; best = k; }
        }
        if (best && bestSim >= 0.8) return BRANDS[best];
    }
    return null;
}

function expandTerms(terms) {
    const out = new Set(terms);
    for (const t of terms) {
        for (const k of [t, t.replace(/s$/, '')]) (SYN[k] || []).forEach(x => out.add(x));
    }
    return out;
}

// Related shops/restaurants for a query that matched nothing
function related(s, terms) {
    const brand = intentOf(s);
    let base = terms.filter(t => t.length >= 3);
    if (brand) base = base.concat(brand[1]);
    const expanded = expandTerms(base);
    const scored = [];
    for (const r of DATA) {
        if (!r.a || !(r.k === 'Shops' || r.k === 'Food & Drink')) continue;
        let n = 0;
        expanded.forEach(t => {
            if (wordStart(r._t, t)) n += 3;
            if (wordStart(r._l, t)) n += 2;
            if (wordStart(r._x, t)) n += 1;
        });
        if (n) scored.push({ r, n });
    }
    scored.sort((a, b) => b.n - a.n || a.r.t.localeCompare(b.r.t));
    return { label: brand ? brand[0] : null, items: scored.slice(0, 5).map(o => o.r) };
}

function noMatchHtml(s, terms) {
    const text = esc(q.value.trim());
    const rel = related(s, terms);
    const seeAll = '<a class="item" href="' + esc(queryUrl()) + '" target="_blank" rel="noopener noreferrer">' +
        '<b>See all suggestions</b><span>for \u201c' + text + '\u201d</span></a>';
    if (!rel.items.length) {
        const places = DATA.filter(r => r.a && (r.k === 'Shops' || r.k === 'Food & Drink'))
            .sort((a, b) => a.t.localeCompare(b.t)).slice(0, 5);
        return '<div class="empty">Here are some places you might like:</div>' + places.map(r =>
            '<a class="item" href="' + esc(r.u) + '" target="_blank" rel="noopener noreferrer"><b>' +
            esc(r.t) + '</b><span>' + esc(r.k) + '</span></a>').join('') + seeAll;
    }
    const head = '<div class="empty">No results for \u201c' + text + '\u201d. Here are some ' +
        (rel.label ? esc(rel.label) : 'similar places') + ' you might like:</div>';
    return head + rel.items.map(r =>
        '<a class="item" href="' + esc(r.u) + '" target="_blank" rel="noopener noreferrer"><b>' +
        esc(r.t) + '</b><span>' + esc(r.k) + '</span></a>').join('') + seeAll;
}

function render() {
    const s = norm(q.value);
    document.body.classList.toggle('has-q', q.value.trim().length > 0);
    active = -1;
    if (!s) { shown = []; list.innerHTML = ''; return; }

    const terms = s.split(' ');
    const scored = DATA
        .map(r => ({ r, n: score(r, s, terms) }))
        .filter(o => o.n > 0)
        .sort((a, b) => b.n - a.n || a.r.t.localeCompare(b.r.t));
    const top = scored.length ? scored[0].n : 0;
    shown = scored.slice(0, 8).map(o => o.r);
    if (intentOf(s) && top < 20) shown = [];   // weak matches: show the related section instead

    list.innerHTML = shown.length
        ? shown.map((r, i) =>
            '<a class="item" data-i="' + i + '" href="' + esc(r.u) +
            '" target="_blank" rel="noopener noreferrer"><b>' + esc(r.t) +
            '</b><span>' + esc(r.k) + '</span></a>').join('')
        : noMatchHtml(s, terms);

    list.innerHTML += '<a class="item smart" href="' + esc(smartUrl()) +
        '" target="_blank" rel="noopener noreferrer"><b>\u2728 Smart search</b>' +
        '<span>meaning-based results for \u201c' + esc(q.value.trim()) + '\u201d</span></a>';
}

function highlight() {
    list.querySelectorAll('.item').forEach((el, i) => el.classList.toggle('active', i === active));
}

q.addEventListener('focus', () => { setOpen(true); render(); });
q.addEventListener('input', () => { setOpen(true); render(); });
q.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown' && shown.length) { e.preventDefault(); active = (active + 1) % shown.length; highlight(); }
    else if (e.key === 'ArrowUp' && shown.length) { e.preventDefault(); active = (active <= 0 ? shown.length : active) - 1; highlight(); }
    else if (e.key === 'Enter' && shown.length) { window.open(shown[Math.max(active, 0)].u, '_blank', 'noopener'); }
    else if (e.key === 'Enter' && q.value.trim()) { window.open(queryUrl(), '_blank', 'noopener'); }
    else if (e.key === 'Escape') { q.blur(); setOpen(false); }
});

document.getElementById('clear').addEventListener('click', () => { q.value = ''; render(); q.focus(); });
document.getElementById('go').addEventListener('click', () => {
    if (shown.length) window.open(shown[0].u, '_blank', 'noopener');
    else if (q.value.trim()) window.open(queryUrl(), '_blank', 'noopener');
    else q.focus();
});
document.getElementById('close').addEventListener('click', () => { q.blur(); setOpen(false); });
document.getElementById('dim').addEventListener('click', () => { q.blur(); setOpen(false); });
const onResize = () => setFrame(document.body.classList.contains('open'));
window.addEventListener('resize', onResize);
try { window.parent.addEventListener('resize', onResize); } catch (e) {}

setFrame(false);
</script>
</body>
</html>
"""


@st.cache_data
def build_search_records(frame):
    records = []
    for _, row in frame.iterrows():
        records.append(
            {
                "t": title_of(row),
                "k": main_category(row),
                "u": get_page_url(row),
                "x": re.sub(r"\s+", " ", str(row.get("content", "")))[:300],
                "l": page_labels(row),
                "a": bool(is_active(row)),
            }
        )
    return records


payload = json.dumps(build_search_records(directory), ensure_ascii=False)
payload = payload.replace("</", "<\\/")

components.html(
    SEARCH_WIDGET
    .replace("__DATA__", payload)
    .replace("__BRANDS__", json.dumps(BRAND_CATEGORIES, ensure_ascii=False).replace("</", "<\\/"))
    .replace("__SYN__", json.dumps({k: sorted(v) for k, v in SYNONYM_MAP.items()}).replace("</", "<\\/"))
    .replace("__SITE_URL__", SITE_URL)
    .replace("__LOGO__", LIVAT_LOGO_URL),
    height=1,
)


# ------------------------------------------------------------
# CATEGORIES BAR (one button in the corner; everything inside it)
# ------------------------------------------------------------
CATEGORY_COLOURS = {
    "Shops": "#bf249b",
    "Food & Drink": "#17efeb",
    "Services": "#1a45d3",
    "Offers & Events": "#EFEA5A",
}


def slug(text):
    return text.replace(" ", "_").replace("&", "and").replace("'", "")


side_css = "".join(
    f".st-key-cat_{slug(name)} details{{border:2px solid {colour} !important;"
    f"border-radius:14px !important;background:{colour}33 !important;}}"
    f".st-key-cat_{slug(name)} summary{{background:{colour} !important;"
    f"font-weight:700;border-radius:12px;}}"
    for name, colour in CATEGORY_COLOURS.items()
)
st.markdown(
    f"""
<style>
{side_css}
/* The corner "Categories" button */
.st-key-catpop {{
    position: fixed !important;
    top: 15px; left: 24px;
    width: auto !important;
    z-index: 1000002;
}}
.st-key-catpop > div > button,
.st-key-catpop [data-testid="stPopover"] > button {{
    background: #171717 !important; color: #ffffff !important;
    border: none !important; border-radius: 26px !important;
    min-height: 46px; padding: 0 22px; font-weight: 700;
}}
[data-testid="stPopoverBody"] {{ min-width: min(340px, 90vw); }}
[data-testid="stPopoverBody"] .stButton > button {{
    min-height: 36px; font-size: 13px; justify-content: flex-start;
    background: #ffffff !important; border: 1px solid #e3d8cf !important;
}}
[data-testid="stPopoverBody"] .stButton > button[kind="primary"] {{
    background: #171717 !important; color: #fff !important;
    border-color: #171717 !important;
}}
@media (max-width: 700px) {{
    .st-key-catpop {{ left: 12px; top: 15px; }}
}}
</style>
""",
    unsafe_allow_html=True,
)

selected = st.session_state.selected_category
selected_sub = st.session_state.selected_subcategory

with st.container(key="catpop"):
    with st.popover("☰ Categories"):
        for category, subs in CATEGORIES.items():
            with st.container(key=f"cat_{slug(category)}"):
                with st.expander(category, expanded=(category == selected)):
                    st.button(
                        f"All {category}",
                        key=f"all_{slug(category)}",
                        width="stretch",
                        type=(
                            "primary"
                            if category == selected and not selected_sub
                            else "secondary"
                        ),
                        on_click=select_category,
                        args=(category,),
                    )
                    for subcategory in subs:
                        st.button(
                            subcategory,
                            key=f"sub_{slug(category)}_{slug(subcategory)}",
                            width="stretch",
                            type=(
                                "primary"
                                if category == selected and subcategory == selected_sub
                                else "secondary"
                            ),
                            on_click=select_subcategory,
                            args=(category, subcategory),
                        )


# ------------------------------------------------------------
# SEARCH RESULTS PAGE WITH SUGGESTIONS  (?q=...)
# ------------------------------------------------------------
def render_primary_cards(frame):
    cols = st.columns(4, gap="medium")
    for i, (_, row) in enumerate(frame.head(32).iterrows()):
        title = title_of(row)
        category = main_category(row)
        with cols[i % 4]:
            st.markdown(
                f"""
                <div class="result-card">
                    <img src="{image_for(title, category)}" alt="{html.escape(title, quote=True)}">
                    <div class="result-body">
                        <div class="result-name">{html.escape(title)}</div>
                        <div class="result-category">{html.escape(category)}</div>
                        <div class="result-description">{html.escape(description_of(row))}</div>
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            st.link_button("View details", get_page_url(row), width="stretch")


def render_suggestion_cards(items, query):
    cols = st.columns(4, gap="medium")
    for i, item in enumerate(items):
        label = REASON_LABELS.get(item["reason"], item["reason"].title())
        go = (
            "?go=" + quote(item["url"], safe="")
            + "&sq=" + quote(query, safe="")
            + "&r=" + item["reason"]
            + "&t=" + str(item["tier"])
        )
        with cols[i % 4]:
            st.markdown(
                f"""
                <div class="result-card">
                    <img src="{image_for(item['title'], item['category'])}" alt="{html.escape(item['title'], quote=True)}">
                    <div class="result-body">
                        <div class="result-name">{html.escape(item['title'])}</div>
                        <div class="result-category">{html.escape(item['category'])}
                            &middot; <b>{html.escape(label)}</b></div>
                        <div class="result-description">{html.escape(item['description'])}</div>
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            st.link_button("View details", go, width="stretch")


q_param = str(st.query_params.get("q", "")).strip()

if q_param:
    response = search_with_suggestions(directory, q_param)
    found = response["results"]
    sug = response["suggestions"]

    # Log once per query per visit (Streamlit reruns on every interaction).
    if st.session_state.get("_logged_query") != q_param:
        st.session_state["_logged_query"] = q_param
        if response["resultCount"] == 0:
            log_event("search_no_results", query=q_param)
        if sug["triggered"]:
            log_event(
                "suggestions_triggered",
                query=q_param,
                resultCount=response["resultCount"],
                topScore=response["topScore"],
                tiersUsed=response["tiersUsed"],
                correctedQuery=sug["correctedQuery"],
            )
            for position, item in enumerate(sug["items"], start=1):
                log_event(
                    "suggestion_impression",
                    query=q_param,
                    url=item["url"],
                    reason=item["reason"],
                    tier=item["tier"],
                    position=position,
                )

    safe_q = html.escape(q_param)
    st.markdown(
        f'<div class="section-title">Search results for "{safe_q}"</div>',
        unsafe_allow_html=True,
    )

    # Clear message: the user's query is never silently replaced.
    if sug["triggered"]:
        hint = sug.get("categoryHint")
        if hint:
            st.markdown(
                f"**We couldn't find \u201c{safe_q}\u201d on our site, but here "
                f"are some {html.escape(hint)} you might like.**"
            )
        elif response["resultCount"] == 0:
            st.markdown(f"**We couldn't find \u201c{safe_q}\u201d.**")
        else:
            st.markdown(f"**Only weak matches for \u201c{safe_q}\u201d.**")
        if sug["correctedQuery"]:
            corrected = sug["correctedQuery"]
            st.markdown(
                f"Did you mean **[{corrected}](?q={quote(corrected, safe='')})**?"
            )

    weak_with_hint = bool(sug.get("categoryHint")) and (
        response["topScore"] < SUGGESTIONS_CONFIG["min_top_score"]
    )
    if not found.empty and not weak_with_hint:
        render_primary_cards(found)

    if sug["triggered"] and sug["items"]:
        section_title = (
            f"Other {html.escape(sug['categoryHint'])}"
            if sug.get("categoryHint")
            else "Suggestions for you"
        )
        st.markdown(
            f'<div class="section-title">{section_title}</div>',
            unsafe_allow_html=True,
        )
        st.caption(
            "These are shops and restaurants on our site that may be what "
            "you are looking for."
        )
        render_suggestion_cards(sug["items"], q_param)
    elif sug["triggered"]:
        st.info("No suggestions are available right now. Try browsing Categories.")
    elif found.empty:
        st.info("No matching pages were found. Try browsing Categories.")

    st.stop()


# ------------------------------------------------------------
# RESULTS
# ------------------------------------------------------------
ai_query = str(st.query_params.get("ai", "")).strip()
ai_note = ""
ai_pending = False

if ai_query:
    results, ai_note, ai_pending = ai_search(directory, ai_query)
    heading = f'Smart results for "{html.escape(ai_query)}"'
    selected_sub = ""
elif selected:
    results = directory[directory.apply(main_category, axis=1) == selected].copy()
    heading = f"Explore {html.escape(selected)}"
else:
    results = directory.iloc[0:0].copy()
    heading = ""

if selected_sub and not results.empty and not ai_query:
    if selected == "Shops":
        results = results[results["title"].apply(lambda t: selected_sub in shop_categories(t))]
    elif selected == "Food & Drink":
        results = results[results.apply(lambda r: food_subcategory(r["title"], r["content"]) == selected_sub, axis=1)]
    elif selected == "Services":
        results = results[results.apply(lambda r: service_subcategory(r["title"], r["content"]) == selected_sub, axis=1)]
    elif selected == "Offers & Events":
        results = results[results.apply(lambda r: event_subcategory(r["title"], r["content"]) == selected_sub, axis=1)]

    heading = f"{html.escape(selected_sub)} results"

if heading:
    st.markdown(f'<div class="section-title">{heading}</div>', unsafe_allow_html=True)

    if ai_query:
        if ai_pending:
            wait_for_ai_model()
        if ai_note:
            st.caption(ai_note)
        if st.button("Clear smart search"):
            st.query_params.clear()
            st.rerun()

    if results.empty:
        st.info(
            "No matching pages were found in the scraped data. "
            "Try another category or search term."
        )
    else:
        cols = st.columns(4, gap="medium")

        for i, (_, row) in enumerate(results.head(32).iterrows()):
            title = title_of(row)
            category = main_category(row)
            image_url = image_for(title, category)
            description = description_of(row)
            target = get_page_url(row)

            with cols[i % 4]:
                st.markdown(
                    f"""
                    <div class="result-card">
                        <img src="{image_url}" alt="{html.escape(title, quote=True)}">
                        <div class="result-body">
                            <div class="result-name">{html.escape(title)}</div>
                            <div class="result-category">{html.escape(category)}</div>
                            <div class="result-description">{html.escape(description)}</div>
                        </div>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )
                st.link_button("View details", target, width="stretch")
