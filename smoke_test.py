"""Quick smoke test exercising each tool's underlying function."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent / "src"))
import server

print("== load_csv")
print(server.load_csv("popular_cities_weather.csv", "cities"))

print("\n== run_sql (top 5 hottest May tmax across all cities)")
out = server.run_sql(
    "SELECT city, ROUND(AVG(tmax), 1) AS mean_tmax "
    "FROM cities WHERE month(date) = 5 "
    "GROUP BY city ORDER BY mean_tmax DESC LIMIT 5",
    "hottest_may",
)
print(out[:600])

print("\n== run_python (Delhi mean summer tmax)")
print(server.run_python(
    "import pandas as pd; "
    "d = cities[cities['city']=='Delhi'].copy(); "
    "d['date'] = pd.to_datetime(d['date']); "
    "round(d[d['date'].dt.month.isin([4,5,6])]['tmax'].mean(), 2)"
))

print("\n== list_session_vars")
print(server.list_session_vars())

print("\n== create_chart (top 5 hottest cities)")
img = server.create_chart("hottest_may", "city", "mean_tmax", "bar",
                          title="Hottest Indian cities — mean May tmax (°C)")
print(f"chart bytes: {len(img.data)} format={img._format}")
Path(__file__).parent.joinpath("smoke_chart.png").write_bytes(img.data)
print("wrote smoke_chart.png")

print("\n== run_notebook")
print(server.run_notebook("cities_weather.deepnote")[:800])

print("\nALL OK")
