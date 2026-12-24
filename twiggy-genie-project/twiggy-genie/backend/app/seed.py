"""Rebuild or refresh the database: `python -m app.seed` migrates to head, then upserts the dataset.

`--reset` drops every table first. It refuses to touch a non-SQLite database without `--force`.
"""

import argparse
import json
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, MetaData, func, select, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app.commerce.rules import ALLERGEN_TAGS, CITIES
from app.config import BACKEND_DIR, get_settings
from app.db import make_engine
from app.models import Dish, Restaurant

RESTAURANT_FIELDS = tuple(c.key for c in Restaurant.__table__.columns)
DISH_FIELDS = tuple(c.key for c in Dish.__table__.columns)


def migrate(engine: Engine) -> None:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")


def drop_all(engine: Engine) -> None:
    found = MetaData()
    found.reflect(engine)
    found.drop_all(engine)


def _load(path: Path, fields: tuple[str, ...]) -> list[dict[str, Any]]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    for row in rows:
        if set(row) != set(fields):
            raise ValueError(f"{path.name}: {row.get('id')} has unexpected fields")
    return rows


def _validate(restaurants: list[dict[str, Any]], dishes: list[dict[str, Any]]) -> None:
    """A tag or city the rules don't know would be a silent safety gap, so refuse to load it."""
    tags = {tag for dish in dishes for tag in dish["allergens"]}
    if not tags <= set(ALLERGEN_TAGS):
        raise ValueError(f"Dataset has allergens the rules don't know: {tags - set(ALLERGEN_TAGS)}")
    cities = {restaurant["city"] for restaurant in restaurants}
    if not cities <= set(CITIES):
        raise ValueError(f"Dataset has cities the rules don't know: {cities - set(CITIES)}")
    orphans = {d["restaurant_id"] for d in dishes} - {r["id"] for r in restaurants}
    if orphans:
        raise ValueError(f"Dishes refer to missing restaurants: {orphans}")


def _upsert(session: Session, model: type, rows: list[dict[str, Any]]) -> None:
    postgres = session.get_bind().dialect.name == "postgresql"
    insert = postgresql.insert if postgres else sqlite.insert
    for start in range(0, len(rows), 500):
        statement = insert(model).values(rows[start : start + 500])
        session.execute(
            statement.on_conflict_do_update(
                index_elements=["id"],
                set_={key: statement.excluded[key] for key in rows[0] if key != "id"},
            )
        )


def seed(engine: Engine, data_dir: Path) -> dict[str, int]:
    restaurants = _load(data_dir / "restaurants.json", RESTAURANT_FIELDS)
    dishes = _load(data_dir / "dishes.json", DISH_FIELDS)
    _validate(restaurants, dishes)
    with Session(engine) as session, session.begin():
        _upsert(session, Restaurant, restaurants)
        _upsert(session, Dish, dishes)
        return {
            "restaurants": session.scalar(select(func.count()).select_from(Restaurant)) or 0,
            "closed_restaurants": session.scalar(
                select(func.count()).select_from(Restaurant).where(Restaurant.is_open.is_(False))
            )
            or 0,
            "dishes": session.scalar(select(func.count()).select_from(Dish)) or 0,
            "orphan_dishes": session.scalar(
                text(
                    "SELECT count(*) FROM dishes d LEFT JOIN restaurants r "
                    "ON r.id = d.restaurant_id WHERE r.id IS NULL"
                )
            )
            or 0,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset", action="store_true", help="drop all tables first")
    parser.add_argument("--force", action="store_true", help="allow --reset on a server database")
    args = parser.parse_args()

    settings = get_settings()
    engine = make_engine(settings.database_url)
    if args.reset:
        if engine.dialect.name != "sqlite" and not args.force:
            parser.error("--reset deletes every user and order; add --force if you mean it")
        drop_all(engine)
    migrate(engine)
    print(json.dumps(seed(engine, settings.data_dir), indent=2))
    engine.dispose()


if __name__ == "__main__":
    main()
