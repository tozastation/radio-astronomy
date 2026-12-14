#!/usr/bin/env bash
set -euo pipefail

# Ontop CLI 5.5.0 + DuckDB JDBC 2.0.1.0 セットアップスクリプト
# 一次情報:
#   - Ontop: https://github.com/ontop/ontop/releases
#   - DuckDB JDBC: https://repo1.maven.org/maven2/org/duckdb/duckdb_jdbc/

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOLS_DIR="$SCRIPT_DIR/.tools"
ONTOP_VERSION="${ONTOP_VERSION:-5.5.0}"
DUCKDB_JDBC_VERSION="${DUCKDB_JDBC_VERSION:-2.0.1.0}"

ONTOP_DIR="$TOOLS_DIR/ontop-cli-${ONTOP_VERSION}"
ONTOP_ZIP="$TOOLS_DIR/ontop-cli-${ONTOP_VERSION}.zip"
JDBC_JAR="$ONTOP_DIR/jdbc/duckdb_jdbc-${DUCKDB_JDBC_VERSION}.jar"

mkdir -p "$TOOLS_DIR"

if [[ ! -x "$ONTOP_DIR/ontop" ]]; then
  echo "[info] Downloading Ontop CLI ${ONTOP_VERSION}..."
  curl -fSL "https://github.com/ontop/ontop/releases/download/ontop-${ONTOP_VERSION}/ontop-cli-${ONTOP_VERSION}.zip" -o "$ONTOP_ZIP"
  mkdir -p "$ONTOP_DIR"
  unzip -q -o "$ONTOP_ZIP" -d "$ONTOP_DIR"
  rm -f "$ONTOP_ZIP"
  chmod +x "$ONTOP_DIR/ontop"
fi

if [[ ! -f "$JDBC_JAR" ]]; then
  echo "[info] Downloading DuckDB JDBC ${DUCKDB_JDBC_VERSION}..."
  mkdir -p "$ONTOP_DIR/jdbc"
  curl -fSL "https://repo1.maven.org/maven2/org/duckdb/duckdb_jdbc/${DUCKDB_JDBC_VERSION}/duckdb_jdbc-${DUCKDB_JDBC_VERSION}.jar" -o "$JDBC_JAR"
fi

ln -sfn "$ONTOP_DIR" "$TOOLS_DIR/ontop"
echo "[ok] Ontop CLI ready at: $TOOLS_DIR/ontop/ontop"
"$TOOLS_DIR/ontop/ontop" --version
