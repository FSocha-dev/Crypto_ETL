from datetime import datetime, timezone

from airflow import DAG
from airflow.operators.python import PythonOperator
from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator
from airflow.providers.postgres.hooks.postgres import PostgresHook
from airflow.sensors.external_task import ExternalTaskSensor

from lib.ddl_index import CREATE_INDEX_TABLES_SQL


INDEX_ID = "CMI3"  # nazwa indeksu (możesz zrobić potem CMI3_CAP, CMI3_EQ)
COINS = ["bitcoin", "ethereum", "solana"]
CURRENCY = "usd"


def compute_index_value(**context) -> float:
    """
    Liczy wartość indeksu dla bieżącej godziny (ts_now).
    Wagi:
      - jeśli market_cap dostępny dla wszystkich 3 coinów -> cap-weight
      - inaczej fallback na equal-weight (1/3).
    Normalizacja:
      - dzielimy ceny przez ceny bazowe P(t0), żeby indeks startował od 100 i
        nie był zdominowany przez BTC.
    """
    hook = PostgresHook(postgres_conn_id="postgres_default")
    conn = hook.get_conn()
    cur = conn.cursor()

    ts_now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)

    try:
        # 1) t0 = pierwszy moment, od którego wszystkie 3 coiny mają dane.
        #    Bierzemy min timestamp per coin, a potem max z nich (żeby mieć wspólny start).
        cur.execute(
            """
            SELECT coin_id, MIN(fetched_at)
            FROM crypto_prices_raw
            WHERE currency = %s AND coin_id = ANY(%s)
            GROUP BY coin_id
            """,
            (CURRENCY, COINS),
        )
        mins = {coin_id: ts for coin_id, ts in cur.fetchall()}
        if len(mins) != len(COINS):
            missing = set(COINS) - set(mins.keys())
            raise ValueError(f"Missing baseline data for coins: {missing}")

        t0 = max(mins.values())

        # 2) Pobierz ceny bazowe P_i(t0)
        p0 = {}
        for coin in COINS:
            cur.execute(
                """
                SELECT price
                FROM crypto_prices_raw
                WHERE coin_id=%s AND currency=%s AND fetched_at <= %s
                ORDER BY fetched_at DESC
                LIMIT 1
                """,
                (coin, CURRENCY, t0),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError(f"No baseline price for {coin} at t0={t0}")
            p0[coin] = float(row[0])

        # 3) Pobierz ceny bieżące P_i(ts_now) oraz market_cap (do wag)
        pt = {}
        caps = {}
        for coin in COINS:
            cur.execute(
                """
                SELECT price, market_cap
                FROM crypto_prices_raw
                WHERE coin_id=%s AND currency=%s AND fetched_at <= %s
                ORDER BY fetched_at DESC
                LIMIT 1
                """,
                (coin, CURRENCY, ts_now),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError(f"No current price for {coin} at ts={ts_now}")
            pt[coin] = float(row[0])
            caps[coin] = row[1]  # może być None

        # 4) Wyznacz wagi
        if all(caps[c] is not None for c in COINS):
            total_cap = float(sum(caps[c] for c in COINS))
            weights = {c: float(caps[c]) / total_cap for c in COINS}
        else:
            # fallback: równe wagi
            weights = {c: 1.0 / len(COINS) for c in COINS}

        # 5) Policzenie indeksu: 100 * Σ w_i * (P(t)/P(t0))
        index_sum = 0.0
        for coin in COINS:
            index_sum += weights[coin] * (pt[coin] / p0[coin])

        index_value = 100.0 * index_sum

        # 6) Zapis wartości indeksu (upsert)
        cur.execute(
            """
            INSERT INTO crypto_index_values (index_id, ts, value)
            VALUES (%s, %s, %s)
            ON CONFLICT (index_id, ts) DO UPDATE SET value = EXCLUDED.value
            """,
            (INDEX_ID, ts_now, index_value),
        )

        # 7) Zapis wag (upsert) - do debug i wykresów udziałów
        cur.executemany(
            """
            INSERT INTO crypto_index_weights (index_id, ts, coin_id, weight)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (index_id, ts, coin_id) DO UPDATE SET weight = EXCLUDED.weight
            """,
            [(INDEX_ID, ts_now, coin, weights[coin]) for coin in COINS],
        )

        conn.commit()
        return index_value

    finally:
        cur.close()
        conn.close()


with DAG(
    dag_id="crypto_index_etl",
    start_date=datetime(2026, 1, 8),
    schedule="@hourly",
    catchup=False,
    tags=["crypto", "index"],
) as dag:

    # A) Sensor: czekamy aż poprzedni DAG wrzuci dane do bazy
    wait_for_prices = ExternalTaskSensor(
        task_id="wait_for_crypto_price_etl",
        external_dag_id="crypto_price_etl",
        external_task_id="load_prices",
        allowed_states=["success"],
        failed_states=["failed", "skipped"],
        timeout=60 * 30,     # 30 min max czekania
        poke_interval=30,    # sprawdzaj co 30s
        mode="poke",
    )

    # B) Tworzenie tabel indeksu
    create_index_tables = SQLExecuteQueryOperator(
        task_id="create_index_tables",
        conn_id="postgres_default",
        sql=CREATE_INDEX_TABLES_SQL,
    )

    # C) Liczenie indeksu i zapis do Postgresa
    compute_index = PythonOperator(
        task_id="compute_index_value",
        python_callable=compute_index_value,
    )

    wait_for_prices >> create_index_tables >> compute_index