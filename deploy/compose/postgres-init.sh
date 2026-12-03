#!/bin/sh
# docker-compose.yml 의 postgres 첫 시작 때 한 번(/docker-entrypoint-initdb.d). 은행 A DB 는 POSTGRES_DB(bank).
# 에이전트 DB(agent — 끝난 요청 기록 등, 스키마 src/langgraph_mini/db/schema.sql)와 허브 devserver DB(hub — 테이블은
# devserver 가 create_all 로 만든다)는 여기서 만든다.
set -e
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -c 'CREATE DATABASE agent' -c 'CREATE DATABASE hub'
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname agent -f /schema/agent_schema.sql
