"""지역별 기상청 초단기예보 조회 API."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from getpass import getpass
from typing import Dict, List, Literal, Optional
from urllib.parse import unquote

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

load_dotenv(Path(__file__).with_name(".env"))
app = FastAPI(title="지역별 초단기예보 API", version="1.0.0")

# 도시별 대표 격자 좌표 (도시 전체의 평균값은 아님)
REGIONS = {
    "서울": (60, 127),
    "부산": (98, 76),
    "대구": (89, 90),
    "인천": (55, 124),
    "광주": (58, 74),
    "대전": (67, 100),
    "울산": (102, 84),
    "제주": (52, 38),
    "세종": (66, 103),
    "경기": (60, 121),  # 수원
    "강원": (73, 134),  # 춘천
    "충북": (69, 106),  # 청주
    "충남": (55, 98),   # 홍성
    "전북": (63, 89),   # 전주
    "전남": (51, 67),   # 무안
    "경북": (88, 106),  # 경북도청
    "경남": (90, 77),   # 창원
}

KST = timezone(timedelta(hours=9))
KMA_URL = (
    "https://apis.data.go.kr/1360000/"
    "VilageFcstInfoService_2.0/getUltraSrtFcst"
)
OBSERVATION_URL = KMA_URL.replace("getUltraSrtFcst", "getUltraSrtNcst")


@app.get("/", include_in_schema=False)
def get_map():
    return FileResponse(Path(__file__).with_name("weather_map.html"))


@app.get("/korea-regions.geojson", include_in_schema=False)
def get_boundaries():
    return FileResponse(Path(__file__).with_name("korea-regions.geojson"), media_type="application/geo+json")


class Forecast(BaseModel):
    forecast_at: datetime
    temperature: Optional[float] = None  # °C
    humidity: Optional[float] = None  # %
    sky_code: Optional[int] = None
    precipitation_type: Optional[int] = None
    precipitation: Optional[str] = None  # 기상청의 강수량 범주 원문
    precipitation_probability: Optional[float] = None  # %
    wind_speed: Optional[float] = None  # m/s


class RegionalWeather(BaseModel):
    region: str
    base_at: datetime
    temperature: float  # 가장 가까운 미래 예보의 기온
    forecasts: List[Forecast]


class WeatherResponse(BaseModel):
    count: int
    items: List[RegionalWeather]


def get_base_at(now: datetime) -> datetime:
    """매시 30분 발표, 45분 이후 조회 가능(한국 표준시)."""
    now = now.astimezone(KST)
    if now.minute < 45:
        now -= timedelta(hours=1)
    return now.replace(minute=30, second=0, microsecond=0)


def parse_number(value: str) -> Optional[float]:
    try:
        number = float(value)
        return number if number not in (-999, -998) else None
    except (TypeError, ValueError):
        return None


def parse_code(value: Optional[str]) -> Optional[int]:
    number = parse_number(value)
    return int(number) if number is not None else None


@app.get("/api/v1/observation")
def get_observation(region: str):
    """기상청 초단기실황: 대표 AWS 관측값 조회."""
    if region not in REGIONS:
        raise HTTPException(404, "지원하지 않는 지역입니다.")
    key = os.getenv("KMA_SERVICE_KEY", "").strip()
    if not key:
        raise HTTPException(503, "KMA_SERVICE_KEY 환경변수를 설정하세요.")

    now = datetime.now(KST)
    base_at = (now - timedelta(minutes=40)).replace(minute=0, second=0, microsecond=0)
    nx, ny = REGIONS[region]
    params = {
        "serviceKey": unquote(key), "numOfRows": 100, "pageNo": 1,
        "dataType": "JSON", "base_date": base_at.strftime("%Y%m%d"),
        "base_time": base_at.strftime("%H%M"), "nx": nx, "ny": ny,
    }
    try:
        response = requests.get(OBSERVATION_URL, params=params, timeout=10)
        response.raise_for_status()
        payload = response.json()["response"]
        if str(payload["header"]["resultCode"]) not in ("00", "0"):
            raise HTTPException(502, f"{region}: 기상청 실황 API 오류")
        values = {item["category"]: item["obsrValue"] for item in payload["body"]["items"]["item"]}
    except (requests.RequestException, ValueError, KeyError, TypeError):
        raise HTTPException(502, f"{region}: 실황 연결 또는 응답 오류")

    temperature = parse_number(values.get("T1H"))
    if temperature is None:
        raise HTTPException(502, f"{region}: 실황 기온 정보 없음")
    return {
        "region": region, "observed_at": base_at, "temperature": temperature,
        "humidity": parse_number(values.get("REH")),
        "precipitation_type": parse_code(values.get("PTY")),
        "precipitation": parse_number(values.get("RN1")),
        "wind_speed": parse_number(values.get("WSD")),
    }


def fetch_forecast(region: str, base_at: datetime, now: datetime) -> RegionalWeather:
    """외부 API 호출 → 시간대별 항목 묶기 → 응답 모델 변환."""
    key = os.getenv("KMA_SERVICE_KEY", "").strip()
    if not key:
        raise HTTPException(503, "KMA_SERVICE_KEY 환경변수를 설정하세요.")

    nx, ny = REGIONS[region]
    params = {
        # requests가 URL 인코딩하므로 Encoding 키도 먼저 디코딩.
        "serviceKey": unquote(key),
        "numOfRows": 1000,
        "pageNo": 1,
        "dataType": "JSON",
        "base_date": base_at.strftime("%Y%m%d"),
        "base_time": base_at.strftime("%H%M"),
        "nx": nx,
        "ny": ny,
    }

    try:
        response = requests.get(KMA_URL, params=params, timeout=10)
        response.raise_for_status()
        payload = response.json()["response"]
        if str(payload["header"]["resultCode"]) not in ("00", "0"):
            raise HTTPException(502, f"{region}: 기상청 API 오류")
        body = payload["body"]
        items = body["items"]["item"]
        if not isinstance(items, list) or int(body["totalCount"]) != len(items):
            raise HTTPException(502, f"{region}: 예보 데이터가 불완전합니다.")
    except (requests.RequestException, ValueError, KeyError, TypeError):
        # 예외 원문에 인증키가 들어갈 수 있으므로 응답에 노출하지 않음
        raise HTTPException(502, f"{region}: 기상청 API 연결 또는 응답 오류")

    grouped: Dict[datetime, Dict[str, str]] = {}
    try:
        for item in items:
            forecast_at = datetime.strptime(
                item["fcstDate"] + item["fcstTime"], "%Y%m%d%H%M"
            ).replace(tzinfo=KST)
            if forecast_at < now:
                continue
            grouped.setdefault(forecast_at, {})[item["category"]] = item["fcstValue"]
    except (KeyError, TypeError, ValueError):
        raise HTTPException(502, f"{region}: 예보 형식 오류")

    forecasts = []
    for forecast_at, values in sorted(grouped.items()):
        forecasts.append(Forecast(
            forecast_at=forecast_at,
            temperature=parse_number(values.get("T1H")),
            humidity=parse_number(values.get("REH")),
            sky_code=parse_code(values.get("SKY")),
            precipitation_type=parse_code(values.get("PTY")),
            precipitation=values.get("RN1"),
            precipitation_probability=parse_number(values.get("POP")),
            wind_speed=parse_number(values.get("WSD")),
        ))

    if not forecasts or forecasts[0].temperature is None:
        raise HTTPException(502, f"{region}: 다음 예보 기온을 확인할 수 없습니다.")

    return RegionalWeather(
        region=region,
        base_at=base_at,
        temperature=forecasts[0].temperature,
        forecasts=forecasts,
    )


@app.get("/api/v1/regions")
def get_regions():
    return {"regions": [
        {"name": name, "nx": nx, "ny": ny}
        for name, (nx, ny) in REGIONS.items()
    ]}


@app.get("/api/v1/weather", response_model=WeatherResponse)
def get_weather(
    region: Optional[str] = None,
    min_temp: Optional[float] = None,
    sort: Optional[Literal["temperature", "temperature_desc"]] = None,
):
    if region is not None and region not in REGIONS:
        raise HTTPException(404, "지원하지 않는 지역입니다.")

    names = [region] if region is not None else list(REGIONS)
    now = datetime.now(KST)
    base_at = get_base_at(now)

    # 전체 지역 조회에서 외부 요청을 병렬 처리
    with ThreadPoolExecutor(max_workers=8) as pool:
        items = list(pool.map(lambda name: fetch_forecast(name, base_at, now), names))

    if min_temp is not None:
        items = [item for item in items if item.temperature >= min_temp]

    if sort:
        items.sort(key=lambda item: item.temperature,
                   reverse=(sort == "temperature_desc"))

    return WeatherResponse(count=len(items), items=items)


if __name__ == "__main__":
    import uvicorn

    if not os.getenv("KMA_SERVICE_KEY", "").strip():
        os.environ["KMA_SERVICE_KEY"] = getpass("공공데이터포털 인증키를 입력하세요: ").strip()
    uvicorn.run(app, host="127.0.0.1", port=8001)
