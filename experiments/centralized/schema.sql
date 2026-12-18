CREATE SCHEMA IF NOT EXISTS lab4_central;

CREATE TABLE IF NOT EXISTS lab4_central.images (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner text NOT NULL,
    cid text NOT NULL,
    digest bytea NOT NULL CHECK (octet_length(digest) = 32),
    encrypted_size integer NOT NULL CHECK (encrypted_size > 0),
    price bigint CHECK (price > 0)
);

CREATE TABLE IF NOT EXISTS lab4_central.rights (
    image_id bigint REFERENCES lab4_central.images(id),
    actor text NOT NULL,
    PRIMARY KEY (image_id, actor)
);

CREATE TABLE IF NOT EXISTS lab4_central.balances (
    actor text PRIMARY KEY,
    credits bigint NOT NULL CHECK (credits >= 0)
);

CREATE TABLE IF NOT EXISTS lab4_central.audits (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    image_id bigint NOT NULL REFERENCES lab4_central.images(id),
    content bytea NOT NULL,
    digest bytea NOT NULL CHECK (octet_length(digest) = 32)
);
