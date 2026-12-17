-- Fixture for What-If lab spike (W0). Run with executescript on a fresh db.
PRAGMA foreign_keys=OFF;
CREATE TABLE parent(id INTEGER PRIMARY KEY, code TEXT UNIQUE, name TEXT, qty TEXT, note TEXT);
CREATE TABLE child(id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id), v INTEGER);
CREATE TABLE t(
  id INTEGER PRIMARY KEY, a INTEGER, b TEXT, c TEXT, d INTEGER, e INTEGER, f TEXT, g INTEGER, h INTEGER,
  u INTEGER UNIQUE,
  gen INTEGER GENERATED ALWAYS AS (a*2) VIRTUAL,
  CONSTRAINT ck CHECK (g > -1000)
);
CREATE INDEX t_b ON t(b);
CREATE INDEX t_partial ON t(c) WHERE f IS NOT NULL;
CREATE VIEW v_t AS SELECT id, d FROM t;
CREATE TABLE log(x);
CREATE TRIGGER trg AFTER INSERT ON t BEGIN INSERT INTO log VALUES (new.e); END;
INSERT INTO parent VALUES (1,'p1','Alpha','10','x'),(2,'p2','Beta','abc','y'),(3,'p3','Gamma','3.7',NULL),(4,'p4','Delta',NULL,'z');
INSERT INTO child VALUES (1,1,5),(2,1,6),(3,2,7);
INSERT INTO t(id,a,b,c,d,e,f,g,h,u) VALUES (1,1,'b1','c1',1,1,'f',1,1,1),(2,2,'b2','c2',2,2,NULL,2,2,2);
