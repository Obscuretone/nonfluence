"""MariaDB storage for a hosted Nonfluence workspace."""

from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import unicodedata

import pymysql
from pymysql.cursors import DictCursor

from .store import Invalid, MIN_SEARCH_PREFIX, SEARCH_WORD, Store, search_query, validate_scope


PREFIX_INDEX_VERSION = 2
MAX_INDEXED_PREFIX = 16


def fold(word):
    folded = unicodedata.normalize("NFD", word.casefold())
    return "".join(c for c in folded if unicodedata.category(c) != "Mn")


def token(word):
    return sha256(fold(word).encode()).digest()


def prefix_token(word):
    return sha256(b"prefix\0" + word.encode()).digest()


def term_counts(text, *, prefixes=False):
    matches = SEARCH_WORD.findall(unicodedata.normalize("NFC", text))
    if not prefixes:
        return Counter(token(word) for word in matches)
    words = Counter(fold(word) for word in matches)
    counts = Counter({sha256(word.encode()).digest(): count for word, count in words.items()})
    for word, count in words.items():
        for end in range(MIN_SEARCH_PREFIX, min(len(word), MAX_INDEXED_PREFIX) + 1):
            counts[prefix_token(word[:end])] += count
    return counts


def phrase_start(words, phrase):
    return next((i for i, word in enumerate(words) if word == phrase[0]
                 and words[i:i + len(phrase)] == phrase), None)


def search_excerpt(title, markdown, terms, phrases, prefix):
    text = unicodedata.normalize("NFC", markdown)
    words = list(SEARCH_WORD.finditer(text))
    body_words = [fold(word.group()) for word in words]
    phrase_matches = []
    if phrases or len(prefix) > MAX_INDEXED_PREFIX:
        title_words = [fold(word) for word in SEARCH_WORD.findall(unicodedata.normalize("NFC", title))]
        if len(prefix) > MAX_INDEXED_PREFIX and not (
            any(word.startswith(prefix) for word in title_words)
            or any(word.startswith(prefix) for word in body_words)
        ):
            return None
        for phrase in phrases:
            index = phrase_start(body_words, phrase)
            if index is not None:
                phrase_matches.append(index)
            elif phrase_start(title_words, phrase) is None:
                return None
    if not words:
        return ""
    match = min(phrase_matches) if phrase_matches else next(
        (i for i, word in enumerate(body_words) if word in terms or (prefix and word.startswith(prefix))), 0,
    )
    start = max(0, match - 5)
    end = min(len(words), start + 18)
    return ("… " if start else "") + text[words[start].start():words[end - 1].end()] + (
        " …" if end < len(words) else ""
    )


class Database:
    """Expose the parameterized query interface shared with SQLite."""

    def __init__(self, connection):
        self.connection = connection
        self.index_version = None

    @staticmethod
    def sql(query):
        return query.replace("?", "%s").replace(" COLLATE NOCASE", " COLLATE utf8mb4_unicode_ci")

    def execute(self, query, values=()):
        cursor = self.connection.cursor()
        cursor.execute(self.sql(query), values)
        return cursor

    def executemany(self, query, values):
        with self.connection.cursor() as cursor:
            cursor.executemany(self.sql(query), list(values))


class MariaStore(Store):
    def __init__(self, config_path, space, *, write=False, classification="private", nira_url=None):
        validate_scope(space, classification)
        self.space = space
        self.write = write
        self.classification = classification
        self.nira_url = nira_url
        self.config = json.loads(Path(config_path).read_text())
        if (
            not isinstance(self.config, dict)
            or set(self.config) != {"unix_socket", "database", "user"}
            or not all(isinstance(value, str) and value for value in self.config.values())
            or not Path(self.config["unix_socket"]).is_absolute()
            or not all(re.fullmatch(r"[a-zA-Z0-9_]{1,64}", self.config[key]) for key in ("database", "user"))
        ):
            raise Invalid("Use a MariaDB config with a local socket, database and user.")
        with self.connect() as db:
            metadata = db.execute(
                "SELECT schema_version, classification FROM workspace_metadata WHERE singleton = 1"
            ).fetchone()
        if (not metadata or metadata["schema_version"] not in (1, PREFIX_INDEX_VERSION)
                or metadata["classification"] != classification):
            raise Invalid("The database does not match this Nonfluence classification or schema.")

    @contextmanager
    def connect(self, *, mutate=False):
        if mutate and not self.write:
            raise PermissionError("This Nonfluence session is read-only.")
        connection = pymysql.connect(
            **self.config, charset="utf8mb4", cursorclass=DictCursor, binary_prefix=True,
            connect_timeout=5, read_timeout=15, write_timeout=15,
        )
        db = Database(connection)
        try:
            db.execute("SET SESSION innodb_lock_wait_timeout = 10")
            db.execute("START TRANSACTION" if mutate else "START TRANSACTION READ ONLY")
            if mutate:
                # Serialize writers just as SQLite BEGIN IMMEDIATE does. Hierarchy
                # changes, revision checks and idempotent creates share this lock.
                row = db.execute("SELECT schema_version FROM workspace_metadata WHERE singleton = 1 FOR UPDATE").fetchone()
                db.index_version = row["schema_version"]
            yield db
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def session_connection(self, *, mutate=False):
        return self.connect(mutate=mutate)

    def index_version(self, db):
        if db.index_version is None:
            row = db.execute("SELECT schema_version FROM workspace_metadata WHERE singleton = 1").fetchone()
            db.index_version = row["schema_version"]
        return db.index_version

    def index_terms(self, db, target, title, markdown, *, prefixes=None):
        if prefixes is None:
            prefixes = self.index_version(db) == PREFIX_INDEX_VERSION
        title_counts = term_counts(title, prefixes=prefixes)
        body_counts = term_counts(markdown, prefixes=prefixes)
        rows = [(word, target, title_counts[word], body_counts[word]) for word in title_counts.keys() | body_counts.keys()]
        db.execute("DELETE FROM page_terms WHERE page_id = ?", (target,))
        db.executemany(
            "INSERT INTO page_terms(token, page_id, title_hits, body_hits) VALUES (?, ?, ?, ?)",
            rows,
        )
        return rows

    def _index(self, db, target, refs):
        super()._index(db, target, refs)
        page = self._get(db, target)
        self.index_terms(db, target, page["title"], page["markdown"])

    def search(self, query, limit=20):
        literal, groups, last_word = search_query(query, limit)
        if not groups:
            return []
        phrases = [[fold(word) for word in group] for group in groups if len(group) > 1]
        with self.connect() as db:
            prefix = fold(last_word) if last_word and self.index_version(db) == PREFIX_INDEX_VERSION else ""
            exact_words = {fold(word) for group in (groups[:-1] if prefix else groups) for word in group}
            terms = [sha256(word.encode()).digest() for word in sorted(exact_words)]
            if prefix:
                terms.append(prefix_token(prefix[:MAX_INDEXED_PREFIX]))
            return self._search_candidates(db, literal, terms, exact_words, phrases, prefix, limit)

    def _search_candidates(self, db, literal, terms, exact_words, phrases, prefix, limit):
        placeholders = ", ".join("?" for _ in terms)
        candidates = f"""
            SELECT p.id, p.title, p.revision, p.markdown
            FROM (
                SELECT t.page_id, MAX(BINARY scoped.title = BINARY ?) AS exact_title,
                       SUM(4 * t.title_hits + t.body_hits) AS weight
                FROM page_terms t JOIN pages scoped ON scoped.id = t.page_id
                WHERE scoped.space = ? AND t.token IN ({placeholders})
                GROUP BY t.page_id HAVING COUNT(*) = ?
                ORDER BY exact_title DESC, weight DESC, t.page_id LIMIT ? OFFSET ?
            ) matches JOIN pages p ON p.id = matches.page_id
            ORDER BY matches.exact_title DESC, matches.weight DESC, p.id
        """
        # Verify word order and long prefixes before counting a candidate.
        batch_size = 50 if phrases or len(prefix) > MAX_INDEXED_PREFIX else limit
        offset = 0
        results = []
        while True:
            rows = db.execute(candidates, (literal, self.space, *terms, len(terms), batch_size, offset)).fetchall()
            for row in rows:
                snippet = search_excerpt(row["title"], row["markdown"], exact_words, phrases, prefix)
                if snippet is None:
                    continue
                results.append({"id": row["id"], "title": row["title"], "revision": row["revision"],
                                "excerpt": snippet})
                if len(results) == limit:
                    return results
            if len(rows) < batch_size:
                break
            offset += batch_size
        return results
