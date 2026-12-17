"""Generate sample DBs (deterministic). Usage: python samples/make_samples.py [outdir]"""
import random, sqlite3, sys
from pathlib import Path


def shop(path):
    r = random.Random(1)
    c = sqlite3.connect(path)
    c.executescript("""create table customers(id integer primary key, name text, country text);
    create table orders(id integer primary key, customer_id integer, total real, status text);""")  # no index on orders.customer_id: slow join to fix
    c.executemany("insert into customers values(?,?,?)", [(i, f"cust{i}", r.choice("US UK IN DE".split())) for i in range(1, 2001)])
    c.executemany("insert into orders values(?,?,?,?)", [(i, r.randint(1, 2000), round(r.random() * 500, 2), r.choice(["new", "paid", "shipped"])) for i in range(1, 50001)])
    c.commit(); c.close()


def csv_sample(path):
    r = random.Random(2)
    Path(path).write_text("city,temp c,year\n" + "\n".join(f"{r.choice(['Pune','Oslo','Lima'])},{round(r.uniform(-5,40),1)},{r.randint(2000,2024)}" for _ in range(500)) + "\n")


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent)
    shop(out / "shop.db"); csv_sample(out / "weather.csv")
