import os
import json
import sqlite3
from pathlib import Path
from datetime import datetime, date, timedelta
from functools import wraps
from difflib import SequenceMatcher

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, g
)
from werkzeug.security import generate_password_hash, check_password_hash

BASE_DIR = Path(__file__).resolve().parent
DATABASE = Path(os.environ.get("DATABASE_PATH", BASE_DIR / "instance" / "tunhrum.db"))
LEGACY_PRODUCTS = BASE_DIR / "products.json"

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "change-this-before-deploying")


def get_db():
    if "db" not in g:
        DATABASE.parent.mkdir(parents=True, exist_ok=True)
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()



def init_db():
    db = get_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS migrations (
            name TEXT PRIMARY KEY,
            completed_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            nazvanie TEXT NOT NULL,
            kategoria TEXT,
            kolichestvo REAL NOT NULL DEFAULT 1,
            meraizmerenia TEXT,
            data_izgot TEXT,
            srok_godn TEXT,
            storage TEXT NOT NULL,
            data_dobavl TEXT,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            name TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS shopping_list (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            quantity REAL DEFAULT 1,
            unit TEXT DEFAULT '',
            is_done INTEGER DEFAULT 0,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS recipe_ingredients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            quantity REAL DEFAULT 1,
            unit TEXT DEFAULT '',
            FOREIGN KEY (recipe_id) REFERENCES recipes(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS saved_recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            recipe_id INTEGER NOT NULL,
            UNIQUE(user_id, recipe_id),
            FOREIGN KEY (user_id) REFERENCES users(id),
            FOREIGN KEY (recipe_id) REFERENCES recipes(id)
        );
        CREATE TABLE IF NOT EXISTS recipe_tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL COLLATE NOCASE,
            UNIQUE(user_id, name),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS recipe_tag_links (
            recipe_id INTEGER NOT NULL,
            tag_id INTEGER NOT NULL,
            PRIMARY KEY (recipe_id, tag_id),
            FOREIGN KEY (recipe_id) REFERENCES recipes(id) ON DELETE CASCADE,
            FOREIGN KEY (tag_id) REFERENCES recipe_tags(id) ON DELETE CASCADE
        );
    """)

    columns = [
        row["name"]
        for row in db.execute("PRAGMA table_info(recipes)").fetchall()
    ]

    if "is_public" not in columns:
        db.execute("""
            ALTER TABLE recipes
            ADD COLUMN is_public INTEGER NOT NULL DEFAULT 0
        """)
    if "category" not in columns:
        db.execute("""
            ALTER TABLE recipes
            ADD COLUMN category TEXT DEFAULT 'Другое'
        """)
    if "shelf_life_days" not in columns:
        db.execute("""
            ALTER TABLE recipes
            ADD COLUMN shelf_life_days INTEGER NOT NULL DEFAULT 3
        """)

    ingredient_columns = [row["name"] for row in db.execute("PRAGMA table_info(recipe_ingredients)").fetchall()]
    if "substitute" not in ingredient_columns:
        db.execute("ALTER TABLE recipe_ingredients ADD COLUMN substitute TEXT DEFAULT ''")
    db.commit()


    # Однократный перенос старых продуктов из products.json.
    migrated = db.execute(
        "SELECT 1 FROM migrations WHERE name = ?",
        ("products_json_import",)
    ).fetchone()

    if migrated is None and LEGACY_PRODUCTS.exists():
        try:
            with open(LEGACY_PRODUCTS, "r", encoding="utf-8") as file:
                old_products = json.load(file)
        except (json.JSONDecodeError, OSError):
            old_products = []

        for product in old_products:
            db.execute("""
                INSERT INTO products
                (user_id, nazvanie, kategoria, kolichestvo, meraizmerenia,
                 data_izgot, srok_godn, storage, data_dobavl)
                VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                product.get("nazvanie", "Без названия"),
                product.get("kategoria", ""),
                product.get("kolichestvo", 1),
                product.get("meraizmerenia", ""),
                product.get("data_izgot", ""),
                product.get("srok_godn", ""),
                product.get("storage", "Холодильник"),
                product.get("data_dobavl", date.today().isoformat())
            ))
        db.execute(
            "INSERT INTO migrations (name, completed_at) VALUES (?, ?)",
            ("products_json_import", datetime.now().isoformat())
        )
        db.commit()


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if session.get("user_id") is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped_view


def days_left(srok_godn):
    if not srok_godn:
        return None
    try:
        expiry_date = datetime.strptime(srok_godn, "%Y-%m-%d").date()
        return (expiry_date - date.today()).days
    except ValueError:
        return None


def normalize_match_text(value):
    """Нормализация названия продукта или единицы измерения для сравнения."""
    return " ".join((value or "").casefold().replace("ё", "е").split())


def get_unit_info(unit):
    """Возвращает тип единицы и коэффициент перевода в базовую единицу."""
    unit = normalize_match_text(unit)
    units = {
        "кг": ("масса", 1000),
        "kg": ("масса", 1000),
        "килограмм": ("масса", 1000),
        "килограмма": ("масса", 1000),
        "килограммов": ("масса", 1000),
        "г": ("масса", 1),
        "g": ("масса", 1),
        "gram": ("масса", 1),
        "grams": ("масса", 1),
        "gramm": ("масса", 1),
        "гр": ("масса", 1),
        "грамм": ("масса", 1),
        "грамма": ("масса", 1),
        "граммов": ("масса", 1),
        "л": ("объем", 1000),
        "l": ("объем", 1000),
        "litrs": ("объем", 1000),
        "liter": ("объем", 1000),
        "liters": ("объем", 1000),
        "литр": ("объем", 1000),
        "литра": ("объем", 1000),
        "литров": ("объем", 1000),
        "мл": ("объем", 1),
        "ml": ("объем", 1),
        "миллилитр": ("объем", 1),
        "миллилитра": ("объем", 1),
        "миллилитров": ("объем", 1),
        "шт": ("штуки", 1),
        "parts": ("штуки", 1),
        "pcs": ("штуки", 1),
        "piece": ("штуки", 1),
        "pieces": ("штуки", 1),
        "шт.": ("штуки", 1),
        "штука": ("штуки", 1),
        "штуки": ("штуки", 1),
        "штук": ("штуки", 1),
    }
    return units.get(unit, ("ед:" + unit, 1))


def fuzzy_name_match(left, right):
    left = normalize_match_text(left)
    right = normalize_match_text(right)
    if not left or not right:
        return False
    if left in right or right in left:
        return True
    return SequenceMatcher(None, left, right).ratio() >= 0.82


def get_user_products(db, user_id):
    return db.execute("""
        SELECT id, nazvanie, kolichestvo, meraizmerenia
        FROM products WHERE user_id = ?
    """, (user_id,)).fetchall()


def calculate_recipe_match(db, user_id, recipe_id):
    """Сравнивает ингредиенты рецепта с запасами пользователя с переводом кг/г и л/мл."""
    product_rows = db.execute("""
        SELECT nazvanie, kolichestvo, meraizmerenia
        FROM products
        WHERE user_id = ?
    """, (user_id,)).fetchall()

    available = {}
    for product in product_rows:
        name = normalize_match_text(product["nazvanie"])
        dimension, factor = get_unit_info(product["meraizmerenia"])
        try:
            quantity = float(product["kolichestvo"] or 0) * factor
        except (TypeError, ValueError):
            quantity = 0
        key = (name, dimension)
        available[key] = available.get(key, 0) + quantity

    ingredient_rows = db.execute("""
        SELECT id, name, quantity, unit, COALESCE(substitute, '') AS substitute
        FROM recipe_ingredients
        WHERE recipe_id = ?
    """, (recipe_id,)).fetchall()

    required = {}
    for ingredient in ingredient_rows:
        name = normalize_match_text(ingredient["name"])
        unit = ingredient["unit"] or ""
        dimension, factor = get_unit_info(unit)
        key = (name, dimension)
        if key not in required:
            required[key] = {
                "name": ingredient["name"],
                "unit": unit,
                "factor": factor,
                "quantity": 0,
                "substitute": ingredient["substitute"],
                "id": ingredient["id"]
            }
        try:
            quantity = float(ingredient["quantity"] or 0) * factor
        except (TypeError, ValueError):
            quantity = 0
        required[key]["quantity"] += quantity

    missing = []
    matched_count = 0

    for key, ingredient in required.items():
        needed_base = ingredient["quantity"]
        have_base = available.get(key, 0)
        shortage_base = max(needed_base - have_base, 0)
        substitute_available = 0
        substitute_name = ingredient.get("substitute", "")
        if shortage_base > 0.000001 and substitute_name:
            for product in product_rows:
                product_dimension, product_factor = get_unit_info(product["meraizmerenia"])
                if fuzzy_name_match(product["nazvanie"], substitute_name) and product_dimension == key[1]:
                    try:
                        substitute_available += float(product["kolichestvo"] or 0) * product_factor
                    except (TypeError, ValueError):
                        pass
            substitute_used = min(shortage_base, substitute_available)
            have_base += substitute_used
            shortage_base -= substitute_used
        factor = ingredient["factor"]

        if shortage_base <= 0.000001:
            matched_count += 1
        else:
            missing.append({
                "ingredient_id": ingredient.get("id"),
                "name": ingredient["name"],
                "unit": ingredient["unit"],
                "needed": round(needed_base / factor, 3),
                "available": round(have_base / factor, 3),
                "shortage": round(shortage_base / factor, 3),
                "substitute": substitute_name,
                "substitute_available": round(substitute_available / factor, 3) if substitute_available else 0
            })

    total_count = len(required)
    match_percent = round(matched_count / total_count * 100) if total_count else 0

    return {
        "match_count": matched_count,
        "total_count": total_count,
        "match_percent": match_percent,
        "missing_ingredients": missing
    }


@app.before_request
def prepare_database():
    init_db()


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        password_repeat = request.form.get("password_repeat", "")

        if not email or "@" not in email:
            flash("Введите корректный адрес электронной почты.", "error")
        elif len(password) < 8:
            flash("Пароль должен содержать не менее 8 символов.", "error")
        elif password != password_repeat:
            flash("Пароли не совпадают.", "error")
        else:
            db = get_db()
            try:
                cursor = db.execute(
                    "INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
                    (email, generate_password_hash(password, method="pbkdf2:sha256"), datetime.now().isoformat()))
                user_id = cursor.lastrowid

                # Старые продукты достаются первому зарегистрированному пользователю.
                db.execute(
                    "UPDATE products SET user_id = ? WHERE user_id IS NULL",
                    (user_id,)
                )
                db.commit()
                session.clear()
                session["user_id"] = user_id
                session["user_email"] = email
                return redirect(url_for("home"))
            except sqlite3.IntegrityError:
                flash("Аккаунт с такой почтой уже существует.", "error")

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = get_db().execute(
            "SELECT * FROM users WHERE email = ?",
            (email,)
        ).fetchone()

        if user is None or not check_password_hash(user["password_hash"], password):
            flash("Неверная почта или пароль.", "error")
        else:
            session.clear()
            session["user_id"] = user["id"]
            session["user_email"] = user["email"]
            return redirect(url_for("home"))

    return render_template("login.html")

@app.route("/add_category", methods=["POST"])
@login_required
def add_category():
    db = get_db()
    user_id = session["user_id"]
    category = request.form.get("category_name", "").strip()
    if not category:
        flash("Укажи название категории.", "error")
        return redirect(url_for("home"))
    existing = db.execute(
    "SELECT id FROM categories WHERE user_id = ? AND name = ? COLLATE NOCASE",
    (user_id, category)
    ).fetchone()

    if existing:
        flash("Такая категория уже существует.", "error")
        return redirect(url_for("home"))
    db.execute("""
        INSERT INTO categories (user_id, name)
        VALUES (?, ?)
    """, (user_id, category))

    db.commit()

    flash("Категория добавлена!", "success")
    return redirect(url_for("home"))
@app.route("/add_shopping", methods=["POST"])
@login_required
def add_shopping():
    db = get_db()
    user_id = session["user_id"]

    name = request.form.get("name", "").strip()
    quantity = request.form.get("quantity", "1")
    unit = request.form.get("unit", "").strip()

    if not name:
        flash("Укажи название продукта.", "error")
        return redirect(url_for("home"))

    try:
        quantity = float(quantity)
        if quantity <= 0:
            raise ValueError
    except ValueError:
        flash("Количество должно быть положительным числом.", "error")
        return redirect(url_for("home"))

    db.execute("""
        INSERT INTO shopping_list (user_id, name, quantity, unit)
        VALUES (?, ?, ?, ?)
    """, (user_id, name, quantity, unit))

    db.commit()

    return redirect(url_for("home"))
@app.route("/toggle_shopping/<int:item_id>", methods=["POST"])
@login_required
def toggle_shopping(item_id):
    db = get_db()
    user_id = session["user_id"]

    db.execute("""
        UPDATE shopping_list
        SET is_done = CASE
            WHEN is_done = 0 THEN 1
            ELSE 0
        END
        WHERE id = ? AND user_id = ?
    """, (item_id, user_id))

    db.commit()

    return redirect(url_for("home"))
@app.route("/delete_shopping/<int:item_id>", methods=["POST"])
@login_required
def delete_shopping(item_id):
    db = get_db()
    user_id = session["user_id"]

    db.execute("""
        DELETE FROM shopping_list
        WHERE id = ? AND user_id = ?
    """, (item_id, user_id))

    db.commit()

    return redirect(url_for("home"))


@app.route("/add_recipe", methods=["POST"])
@login_required
def add_recipe():
    db = get_db()
    user_id = session["user_id"]

    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    is_public = 1 if request.form.get("is_public") == "1" else 0
    category = request.form.get("category", "Другое").strip() or "Другое"
    try:
        shelf_life_days = max(1, min(30, int(request.form.get("shelf_life_days", "3"))))
    except ValueError:
        shelf_life_days = 3

    names = request.form.getlist("ingredient_name")
    quantities = request.form.getlist("ingredient_quantity")
    units = request.form.getlist("ingredient_unit")
    substitutes = request.form.getlist("ingredient_substitute")

    if not name:
        flash("Укажи название блюда.", "error")
        return redirect(url_for("home"))

    ingredients = []

    for index, (ingredient_name, quantity, unit) in enumerate(zip(names, quantities, units)):
        ingredient_name = ingredient_name.strip()

        if not ingredient_name:
            continue

        try:
            quantity = float(quantity)
            if quantity <= 0:
                raise ValueError
        except ValueError:
            flash("Проверь количество ингредиентов.", "error")
            return redirect(url_for("home"))

        substitute = substitutes[index].strip() if index < len(substitutes) else ""
        ingredients.append((ingredient_name, quantity, unit.strip(), substitute))

    if not ingredients:
        flash("Добавь хотя бы один ингредиент.", "error")
        return redirect(url_for("home"))

    cursor = db.execute(
        """
        INSERT INTO recipes (user_id, name, description, is_public, category, shelf_life_days)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (user_id, name, description, is_public, category, shelf_life_days)
    )

    recipe_id = cursor.lastrowid

    tag_names = request.form.getlist("tags")
    new_tags = request.form.get("new_tags", "")

    tag_names.extend(
        tag.strip()
        for tag in new_tags.split(",")
        if tag.strip()
    )

    tag_names = list(dict.fromkeys(tag_names))

    for tag_name in tag_names:
        tag_name = tag_name.strip()

        if not tag_name:
            continue

        db.execute("""
            INSERT OR IGNORE INTO recipe_tags (user_id, name)
            VALUES (?, ?)
        """, (user_id, tag_name))

        tag = db.execute("""
            SELECT id FROM recipe_tags
            WHERE user_id = ? AND name = ? COLLATE NOCASE
        """, (user_id, tag_name)).fetchone()

        db.execute("""
            INSERT OR IGNORE INTO recipe_tag_links (recipe_id, tag_id)
            VALUES (?, ?)
        """, (recipe_id, tag["id"]))

    for ingredient_name, quantity, unit, substitute in ingredients:
        db.execute("""
            INSERT INTO recipe_ingredients
            (recipe_id, name, quantity, unit, substitute)
            VALUES (?, ?, ?, ?, ?)
        """, (recipe_id, ingredient_name, quantity, unit, substitute))

    db.commit()

    return redirect(url_for("home"))

@app.route("/save_recipe/<int:recipe_id>", methods=["POST"])
@login_required
def save_recipe(recipe_id):
    db = get_db()
    user_id = session["user_id"]

    recipe = db.execute("""
        SELECT id FROM recipes
        WHERE id = ? AND (user_id = ? OR is_public = 1)
    """, (recipe_id, user_id)).fetchone()

    if recipe:
        db.execute("""
            INSERT OR IGNORE INTO saved_recipes (user_id, recipe_id)
            VALUES (?, ?)
        """, (user_id, recipe_id))

        db.commit()

    return redirect(url_for("home"))


@app.route("/add_missing_to_shopping/<int:recipe_id>", methods=["POST"])
@login_required
def add_missing_to_shopping(recipe_id):
    db = get_db()
    user_id = session["user_id"]

    recipe = db.execute("""
        SELECT id FROM recipes
        WHERE id = ? AND (user_id = ? OR is_public = 1)
    """, (recipe_id, user_id)).fetchone()

    if recipe is None:
        flash("Рецепт не найден.", "error")
        return redirect(url_for("recipes_page"))

    match = calculate_recipe_match(db, user_id, recipe_id)

    if not match["missing_ingredients"]:
        flash("У тебя уже есть все ингредиенты для этого рецепта!", "success")
        return redirect(url_for("recipes_page"))

    for ingredient in match["missing_ingredients"]:
        db.execute("""
            INSERT INTO shopping_list (user_id, name, quantity, unit)
            VALUES (?, ?, ?, ?)
        """, (
            user_id,
            ingredient["name"],
            ingredient["shortage"],
            ingredient["unit"]
        ))

    db.commit()
    flash("Недостающие ингредиенты добавлены в список покупок.", "success")
    return redirect(url_for("recipes_page"))


@app.route("/cook_recipe/<int:recipe_id>", methods=["POST"])
@login_required
def cook_recipe(recipe_id):
    db = get_db()
    user_id = session["user_id"]
    recipe = db.execute("""
        SELECT * FROM recipes
        WHERE id = ? AND (user_id = ? OR is_public = 1)
    """, (recipe_id, user_id)).fetchone()
    if recipe is None:
        flash("Рецепт не найден.", "error")
        return redirect(url_for("recipes_page"))

    mode = request.form.get("mode", "full")
    skipped_ids = {int(x) for x in request.form.getlist("skip_ingredient_ids") if x.isdigit()}
    match = calculate_recipe_match(db, user_id, recipe_id)
    if match["missing_ingredients"] and mode == "full":
        flash("Не хватает ингредиентов. Выбери способ приготовления или добавь продукты в покупки.", "error")
        return redirect(url_for("recipes_page"))

    ingredients = db.execute("""
        SELECT id, name, quantity, unit FROM recipe_ingredients WHERE recipe_id = ?
    """, (recipe_id,)).fetchall()
    try:
        for ingredient in ingredients:
            if ingredient["id"] in skipped_ids:
                continue
            dimension, recipe_factor = get_unit_info(ingredient["unit"])
            needed = float(ingredient["quantity"] or 0) * recipe_factor
            remaining = needed
            products = db.execute("""
                SELECT id, nazvanie, kolichestvo, meraizmerenia
                FROM products WHERE user_id = ? ORDER BY id
            """, (user_id,)).fetchall()
            for product in products:
                product_dimension, product_factor = get_unit_info(product["meraizmerenia"])
                if (normalize_match_text(product["nazvanie"]) != normalize_match_text(ingredient["name"])
                        or product_dimension != dimension):
                    continue
                available = float(product["kolichestvo"] or 0) * product_factor
                used = min(available, remaining)
                left = available - used
                remaining -= used
                if left <= 0.000001:
                    db.execute("DELETE FROM products WHERE id = ? AND user_id = ?", (product["id"], user_id))
                else:
                    db.execute("UPDATE products SET kolichestvo = ? WHERE id = ? AND user_id = ?",
                               (left / product_factor, product["id"], user_id))
                if remaining <= 0.000001:
                    break
            if remaining > 0.000001:
                substitute_row = db.execute("SELECT substitute FROM recipe_ingredients WHERE id = ?", (ingredient["id"],)).fetchone()
                substitute_name = (substitute_row["substitute"] or "").strip() if substitute_row else ""
                if substitute_name:
                    substitute_products = db.execute("SELECT id, nazvanie, kolichestvo, meraizmerenia FROM products WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()
                    for product in substitute_products:
                        product_dimension, product_factor = get_unit_info(product["meraizmerenia"])
                        if fuzzy_name_match(product["nazvanie"], substitute_name) and product_dimension == dimension:
                            available = float(product["kolichestvo"] or 0) * product_factor
                            used = min(available, remaining)
                            left = available - used
                            remaining -= used
                            if left <= 0.000001:
                                db.execute("DELETE FROM products WHERE id = ? AND user_id = ?", (product["id"], user_id))
                            else:
                                db.execute("UPDATE products SET kolichestvo = ? WHERE id = ? AND user_id = ?", (left / product_factor, product["id"], user_id))
                            if remaining <= 0.000001:
                                break
            # mode=available intentionally consumes only what is present.
            # Unchecked missing ingredients are also cooked partially in custom mode.

        today = date.today()
        shelf_days = int(recipe["shelf_life_days"] or 3)
        db.execute("""
            INSERT INTO products
            (user_id, nazvanie, kategoria, kolichestvo, meraizmerenia,
             data_izgot, srok_godn, storage, data_dobavl)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (user_id, recipe["name"], "Готовое", 1, "порция",
              today.isoformat(), (today + timedelta(days=shelf_days)).isoformat(),
              "Холодильник", today.isoformat()))
        db.commit()
    except Exception:
        db.rollback()
        raise
    flash("Блюдо приготовлено и добавлено в холодильник!", "success")
    return redirect(url_for("recipes_page"))


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/", methods=["GET", "POST"])
def home():
    if session.get("user_id") is None:
        return redirect(url_for("login"))

    db = get_db()
    user_id = session["user_id"]
    categories = db.execute(
        "SELECT * FROM categories WHERE user_id = ?",
        (user_id,)
    ).fetchall()
    available_tags = db.execute("""
        SELECT name FROM recipe_tags
        WHERE user_id = ?
        ORDER BY name
    """, (user_id,)).fetchall()
    shopping_items = db.execute(
        "SELECT * FROM shopping_list WHERE user_id = ? ORDER BY id DESC",
        (user_id,)
    ).fetchall()
    recipes = db.execute("""
        SELECT *
        FROM recipes
        WHERE user_id = ? OR is_public = 1
        ORDER BY id DESC
    """, (user_id,)).fetchall()
    saved_recipes = db.execute("""
        SELECT recipe_id FROM saved_recipes
        WHERE user_id = ?
    """, (user_id,)).fetchall()

    saved_recipe_ids = [row["recipe_id"] for row in saved_recipes]

    recipe_list = []

    for recipe in recipes:
        recipe = dict(recipe)
        recipe["ingredients"] = db.execute(
            "SELECT * FROM recipe_ingredients WHERE recipe_id = ?",
            (recipe["id"],)
        ).fetchall()
        recipe_list.append(recipe)

    if request.method == "POST":
        nazvanie = request.form.get("food", "").strip()
        if not nazvanie:
            flash("Укажи название продукта.", "error")
            return redirect(url_for("home"))

        try:
            kolichestvo = float(request.form.get("kolvo", "1"))
            if kolichestvo <= 0:
                raise ValueError
        except ValueError:
            flash("Количество должно быть положительным числом.", "error")
            return redirect(url_for("home"))

        db.execute("""
            INSERT INTO products
            (user_id, nazvanie, kategoria, kolichestvo, meraizmerenia,
             data_izgot, srok_godn, storage, data_dobavl)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            user_id,
            nazvanie,
            request.form.get("kategoria", ""),
            kolichestvo,
            request.form.get("meraizmerenia", ""),
            request.form.get("data0", ""),
            request.form.get("data", ""),
            request.form.get("storage", "Холодильник"),
            date.today().isoformat()
        ))
        db.commit()
        return redirect(url_for("home"))

    search = request.args.get("q", "").strip()

    rows = db.execute("""
        SELECT * FROM products
        WHERE user_id = ? AND nazvanie LIKE ?
        ORDER BY id DESC
    """, (user_id, f"%{search}%")).fetchall()
    if search and not rows:
        candidates = db.execute("SELECT * FROM products WHERE user_id = ? ORDER BY id DESC", (user_id,)).fetchall()
        rows = [row for row in candidates if fuzzy_name_match(search, row["nazvanie"])]

    products = []
    holodil, shkaf, morozilka = [], [], []
    for row in rows:
        product = dict(row)
        product["ostalos"] = days_left(product["srok_godn"])
        products.append(product)
        if product["storage"] == "Холодильник":
            holodil.append(product)
        elif product["storage"] == "Шкаф":
            shkaf.append(product)
        elif product["storage"] == "Морозилка":
            morozilka.append(product)

    return render_template(
        "tunhrum.html",
        products=products,
        holodil=holodil,
        shkaf=shkaf,
        categories=categories,
        shopping_items=shopping_items,
        recipes=recipe_list,
        saved_recipe_ids=saved_recipe_ids,
        available_tags=available_tags,
        morozilka=morozilka
        
    )

@app.route("/recipes")
@login_required
def recipes_page():
    db = get_db()
    user_id = session["user_id"]

    search = request.args.get("q", "").strip()

    recipes = db.execute("""
        SELECT DISTINCT recipes.*
        FROM recipes
        LEFT JOIN recipe_ingredients
            ON recipes.id = recipe_ingredients.recipe_id
        LEFT JOIN recipe_tag_links
            ON recipes.id = recipe_tag_links.recipe_id
        LEFT JOIN recipe_tags
            ON recipe_tag_links.tag_id = recipe_tags.id
        WHERE (recipes.user_id = ? OR recipes.is_public = 1)
        AND (
            recipes.name LIKE ?
            OR recipe_ingredients.name LIKE ?
            OR recipe_tags.name LIKE ?
            OR recipes.category LIKE ?
        )
        ORDER BY recipes.id DESC
    """, (
        user_id,
        f"%{search}%",
        f"%{search}%",
        f"%{search}%",
        f"%{search}%"
    )).fetchall()

    if search and not recipes:
        all_recipes = db.execute("SELECT * FROM recipes WHERE user_id = ? OR is_public = 1", (user_id,)).fetchall()
        fuzzy_ids = []
        for candidate in all_recipes:
            parts = [candidate["name"], candidate["category"] or ""]
            parts += [r["name"] for r in db.execute("SELECT name FROM recipe_ingredients WHERE recipe_id = ?", (candidate["id"],)).fetchall()]
            parts += [r["name"] for r in db.execute("SELECT recipe_tags.name AS name FROM recipe_tags JOIN recipe_tag_links ON recipe_tags.id = recipe_tag_links.tag_id WHERE recipe_tag_links.recipe_id = ?", (candidate["id"],)).fetchall()]
            if any(fuzzy_name_match(search, part) for part in parts):
                fuzzy_ids.append(candidate["id"])
        if fuzzy_ids:
            placeholders = ",".join("?" for _ in fuzzy_ids)
            recipes = db.execute(f"SELECT * FROM recipes WHERE id IN ({placeholders}) ORDER BY id DESC", fuzzy_ids).fetchall()

    recipe_list = []

    for recipe in recipes:
        recipe = dict(recipe)

        recipe["ingredients"] = db.execute(
            "SELECT * FROM recipe_ingredients WHERE recipe_id = ?",
            (recipe["id"],)
        ).fetchall()

        recipe["tags"] = db.execute("""
            SELECT recipe_tags.name
            FROM recipe_tags
            JOIN recipe_tag_links
                ON recipe_tags.id = recipe_tag_links.tag_id
            WHERE recipe_tag_links.recipe_id = ?
        """, (recipe["id"],)).fetchall()

        recipe_list.append(recipe)

    for recipe in recipe_list:
        match = calculate_recipe_match(db, user_id, recipe["id"])
        recipe.update(match)

    recipe_list.sort(
        key=lambda recipe: (
            recipe["match_percent"],
            recipe["match_count"],
            -len(recipe["missing_ingredients"])
        ),
        reverse=True
    )

    saved_recipes = db.execute("""
        SELECT recipe_id FROM saved_recipes
        WHERE user_id = ?
    """, (user_id,)).fetchall()

    saved_recipe_ids = [row["recipe_id"] for row in saved_recipes]

    return render_template(
        "recipes.html",
        recipes=recipe_list,
        saved_recipe_ids=saved_recipe_ids,
        recipe_categories=[r["category"] for r in db.execute("SELECT DISTINCT category FROM recipes WHERE user_id = ? AND category IS NOT NULL ORDER BY category", (user_id,)).fetchall()]
    )

@app.route("/edit_recipe/<int:recipe_id>", methods=["GET", "POST"])
@login_required
def edit_recipe(recipe_id):
    db = get_db()
    user_id = session["user_id"]
    recipe = db.execute("SELECT * FROM recipes WHERE id = ? AND user_id = ?", (recipe_id, user_id)).fetchone()
    if recipe is None:
        flash("Можно редактировать только свои рецепты.", "error")
        return redirect(url_for("recipes_page"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "Другое").strip() or "Другое"
        is_public = 1 if request.form.get("is_public") == "1" else 0
        try:
            shelf_days = max(1, min(30, int(request.form.get("shelf_life_days", "3"))))
        except ValueError:
            shelf_days = 3
        names = request.form.getlist("ingredient_name")
        quantities = request.form.getlist("ingredient_quantity")
        units = request.form.getlist("ingredient_unit")
        substitutes = request.form.getlist("ingredient_substitute")
        valid = []
        for i, (ingredient_name, quantity, unit) in enumerate(zip(names, quantities, units)):
            ingredient_name = ingredient_name.strip()
            if not ingredient_name:
                continue
            try:
                quantity = float(quantity)
                if quantity <= 0:
                    raise ValueError
            except ValueError:
                flash("Проверь количество ингредиентов.", "error")
                return redirect(url_for("edit_recipe", recipe_id=recipe_id))
            valid.append((ingredient_name, quantity, unit.strip(), substitutes[i].strip() if i < len(substitutes) else ""))
        if not name or not valid:
            flash("Укажи название и хотя бы один ингредиент.", "error")
            return redirect(url_for("edit_recipe", recipe_id=recipe_id))
        db.execute("UPDATE recipes SET name = ?, description = ?, category = ?, is_public = ?, shelf_life_days = ? WHERE id = ? AND user_id = ?",
                   (name, description, category, is_public, shelf_days, recipe_id, user_id))
        db.execute("DELETE FROM recipe_ingredients WHERE recipe_id = ?", (recipe_id,))
        for item in valid:
            db.execute("INSERT INTO recipe_ingredients (recipe_id, name, quantity, unit, substitute) VALUES (?, ?, ?, ?, ?)", (recipe_id, *item))
        db.commit()
        flash("Рецепт обновлён.", "success")
        return redirect(url_for("recipes_page"))
    ingredients = db.execute("SELECT * FROM recipe_ingredients WHERE recipe_id = ?", (recipe_id,)).fetchall()
    return render_template("edit_recipe.html", recipe=recipe, ingredients=ingredients)


@app.route("/delete_recipe/<int:recipe_id>", methods=["POST"])
@login_required
def delete_recipe(recipe_id):
    db = get_db()
    owned = db.execute("SELECT id FROM recipes WHERE id = ? AND user_id = ?", (recipe_id, session["user_id"])).fetchone()
    if owned:
        db.execute("DELETE FROM saved_recipes WHERE recipe_id = ?", (recipe_id,))
        db.execute("DELETE FROM recipes WHERE id = ? AND user_id = ?", (recipe_id, session["user_id"]))
        db.commit()
    flash("Рецепт удалён.", "success")
    return redirect(url_for("recipes_page"))

@app.route("/delete/<int:product_id>", methods=["POST"])
@login_required
def delete(product_id):
    db = get_db()
    db.execute(
        "DELETE FROM products WHERE id = ? AND user_id = ?",
        (product_id, session["user_id"])
    )
    db.commit()
    return redirect(url_for("home"))


@app.route("/edit/<int:product_id>", methods=["GET", "POST"])
@login_required
def edit(product_id):
    db = get_db()
    product = db.execute(
        "SELECT * FROM products WHERE id = ? AND user_id = ?",
        (product_id, session["user_id"])
    ).fetchone()

    if product is None:
        return redirect(url_for("home"))

    if request.method == "POST":
        try:
            kolichestvo = float(request.form.get("kolvo", "1"))
            if kolichestvo <= 0:
                raise ValueError
        except ValueError:
            flash("Количество должно быть положительным числом.", "error")
            return redirect(url_for("edit", product_id=product_id))

        db.execute("""
            UPDATE products
            SET nazvanie = ?, kolichestvo = ?, meraizmerenia = ?,
                kategoria = ?, data_izgot = ?, srok_godn = ?, storage = ?
            WHERE id = ? AND user_id = ?
        """, (
            request.form.get("food", "").strip(),
            kolichestvo,
            request.form.get("meraizmerenia", ""),
            request.form.get("kategoria", ""),
            request.form.get("data0", ""),
            request.form.get("data", ""),
            request.form.get("storage", "Холодильник"),
            product_id,
            session["user_id"]
        ))
        db.commit()
        return redirect(url_for("home"))

    categories = db.execute("SELECT name FROM categories WHERE user_id = ? ORDER BY name", (session["user_id"],)).fetchall()
    return render_template("edit.html", product=product, product_id=product_id, categories=categories)


if __name__ == "__main__":
    with app.app_context():
        init_db()
    app.run(debug=True)
