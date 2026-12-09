-- Runs once, when the Postgres volume is first created. Tests use this database, so they never touch the app's data.
CREATE DATABASE gateway_test;
