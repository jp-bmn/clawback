#!/usr/bin/env bash
# Local single-node MongoDB replica set for tests (transactions and change streams need one).
# Uses Docker if available; otherwise prints the mongod command to run.
set -euo pipefail

NAME=clawback-mongo
URI="mongodb://localhost:27017/?replicaSet=rs0&directConnection=true"

if command -v docker >/dev/null 2>&1; then
  if ! docker ps --format '{{.Names}}' | grep -q "^${NAME}$"; then
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    docker run -d --name "$NAME" -p 27017:27017 mongo:7 --replSet rs0 --bind_ip_all >/dev/null
    echo "Waiting for mongod..."
    for _ in $(seq 1 30); do
      docker exec "$NAME" mongosh --quiet --eval "db.adminCommand('ping').ok" >/dev/null 2>&1 && break
      sleep 1
    done
    docker exec "$NAME" mongosh --quiet --eval \
      "try { rs.status().ok } catch (e) { rs.initiate({_id:'rs0', members:[{_id:0, host:'localhost:27017'}]}).ok }"
  fi
  echo "Ready. export MONGO_TEST_URI=\"$URI\""
else
  echo "Docker not found. With mongod installed, run:"
  echo "  mkdir -p /tmp/rs0 && mongod --replSet rs0 --dbpath /tmp/rs0 --port 27017 --fork --logpath /tmp/rs0.log"
  echo "  mongosh --eval \"rs.initiate({_id:'rs0', members:[{_id:0, host:'localhost:27017'}]})\""
  echo "Then: export MONGO_TEST_URI=\"$URI\""
  exit 1
fi
