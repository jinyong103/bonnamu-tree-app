import streamlit as st
import io
import math
import json
import base64
from datetime import datetime
from PIL import Image, ExifTags, ImageOps
from pillow_heif import register_heif_opener
register_heif_opener()
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials
from google import genai
from google.genai import types

st.set_page_config(page_title="본나무와환경(주) 수목 이력관리", layout="wide")

# --- 1. 비밀번호 잠금 ---
def check_password():
    if "authenticated" not in st.session_state:
        st.session_state["authenticated"] = False
    if st.session_state["authenticated"]:
        return True

    st.title("🔒 본나무와환경(주) 비공개 수목 이력관리")
    pwd = st.text_input("접속 비밀번호를 입력하세요", type="password")
    if st.button("로그인", type="primary"):
        if pwd == st.secrets["APP_PASSWORD"]:
            st.session_state["authenticated"] = True
            st.rerun()
        else:
            st.error("비밀번호가 일치하지 않습니다.")
    return False

if not check_password():
    st.stop()

# --- 2. 구글 시트 연결 ---
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]

@st.cache_resource
def get_google_client():
    creds = Credentials.from_service_account_info(
        dict(st.secrets["gcp_service_account"]), scopes=SCOPES
    )
    return gspread.authorize(creds)

gc = get_google_client()
SHEET_NAME = st.secrets.get("SHEET_NAME", "본나무와환경_수목이력DB")

def get_worksheets():
    sh = gc.open(SHEET_NAME)
    ws_trees = sh.worksheet("trees")
    ws_hist = sh.worksheet("history")
    if not ws_trees.get_all_values():
        ws_trees.append_row(["tree_id", "site_name", "species", "lat", "lon", "ref_photo_id", "created_at"])
    if not ws_hist.get_all_values():
        ws_hist.append_row(["tree_id", "visit_date", "dbh", "symptoms", "treatment", "photo_id"])
    return ws_trees, ws_hist

ws_trees, ws_hist = get_worksheets()

# --- 3. 음성 -> 진료 차트 자동 분석 (Gemini) ---
def analyze_voice_memo(audio_bytes):
    client = genai.Client(api_key=st.secrets["GEMINI_API_KEY"])
    prompt = """
    당신은 대한민국 나무의사의 현장 음성 메모를 정리하는 전문 비서입니다.
    녹음된 음성을 듣고 아래 5개 항목을 JSON 형식으로 추출하세요.
    음성에 언급되지 않은 항목은 빈 문자열("")로 두세요.
    - site_name: 현장명 또는 고객명 (예: 칠곡 동명면 OOO 전원주택)
    - species: 수종 (예: 소나무, 느티나무)
    - dbh: 흉고직경 (예: 28cm)
    - symptoms: 진단 소견 및 병해충 증상 (전문 용어에 맞게 깔끔히 정리)
    - treatment: 처방 및 방제 내역 (약제명, 시공 방법 등 깔끔히 정리)
    """
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=[
            prompt,
            types.Part.from_bytes(data=audio_bytes, mime_type="audio/wav")
        ],
        config=types.GenerateContentConfig(response_mime_type="application/json")
    )
    return json.loads(response.text)

# --- 4. 사진 압축 저장 & 불러오기 (바이트 데이터 직접 처리) ---
def compress_photo_to_b64(file_bytes):
    img = Image.open(io.BytesIO(file_bytes))
    img = ImageOps.exif_transpose(img)
    if img.mode != "RGB":
        img = img.convert("RGB")
    img.thumbnail((450, 450))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=65)
    b64_str = base64.b64encode(buf.getvalue()).decode("utf-8")
    if len(b64_str) > 48000:
        img.thumbnail((320, 320))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=50)
        b64_str = base64.b64encode(buf.getvalue()).decode("utf-8")
    return b64_str

def load_photo_from_b64(b64_str):
    if not b64_str or len(str(b64_str)) < 50:
        return None
    try:
        return base64.b64decode(b64_str)
    except Exception:
        return None

# --- 5. GPS EXIF 추출 & 거리 계산 (바이트 데이터 직접 처리) ---
def _convert_to_degrees(value):
    return float(value[0]) + (float(value[1]) / 60.0) + (float(value[2]) / 3600.0)

def get_gps_from_image(file_bytes):
    try:
        img = Image.open(io.BytesIO(file_bytes))
        exif = img.getexif()
        if not exif:
            return None, None
        gps_ifd = exif.get_ifd(0x8825)
        if not gps_ifd:
            return None, None
        gps_data = {ExifTags.GPSTAGS.get(k, k): v for k, v in gps_ifd.items()}
        if "GPSLatitude" in gps_data and "GPSLongitude" in gps_data:
            lat = _convert_to_degrees(gps_data["GPSLatitude"])
            if gps_data.get("GPSLatitudeRef") != "N":
                lat = -lat
            lon = _convert_to_degrees(gps_data["GPSLongitude"])
            if gps_data.get("GPSLongitudeRef") != "E":
                lon = -lon
            return round(lat, 6), round(lon, 6)
    except Exception:
        pass
    return None, None

def calc_distance_m(lat1, lon1, lat2, lon2):
    R = 6371000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2)**2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2)**2
    return R * (2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)))

# --- 6. 데이터 불러오기 ---
trees_records = ws_trees.get_all_records()
trees_df = pd.DataFrame(trees_records) if trees_records else pd.DataFrame(
    columns=["tree_id", "site_name", "species", "lat", "lon", "ref_photo_id", "created_at"]
)

for k, default in [("v_site", ""), ("v_species", "소나무"), ("v_dbh", ""), ("v_symptoms", ""), ("v_treatment", "")]:
    if k not in st.session_state:
        st.session_state[k] = default

# --- UI 시작 ---
st.title("🌲 본나무와환경(주) 비공개 수목 이력관리")

if "flash_msg" in st.session_state:
    st.success(st.session_state.pop("flash_msg"))

tab1, tab2 = st.tabs(["📸 현장 기록 등록 (GPS 자동매칭)", "🗺️ 수목별 진료 차트 & 지도"])

with tab1:
    st.subheader("1. 현장 사진 업로드")
    uploaded_file = st.file_uploader("현장 수목 사진을 올려주세요")

    if uploaded_file is not None:
        # 파일 바이트를 한 번만 꺼내서 재사용 (HEIC 중복 읽기 버그 방지)
        file_bytes = uploaded_file.getvalue()

        col_img, col_info = st.columns([1, 2])
        with col_img:
            try:
                preview_img = ImageOps.exif_transpose(Image.open(io.BytesIO(file_bytes)))
                st.image(preview_img, caption="오늘 촬영한 사진", use_container_width=True)
            except Exception as e:
                st.error(f"사진을 읽을 수 없습니다: {e}")

        lat, lon = get_gps_from_image(file_bytes)
        with col_info:
            if lat and lon:
                st.success(f"📍 GPS 추출 성공! (위도: {lat}, 경도: {lon})")
            else:
                st.warning("⚠️ 사진에 GPS 정보가 없습니다. 아래에 좌표를 직접 입력하세요.")
                lat = st.number_input("위도 (Latitude)", value=35.991230, format="%.6f")
                lon = st.number_input("경도 (Longitude)", value=128.401230, format="%.6f")

            nearby_trees = []
            if not trees_df.empty:
                for _, row in trees_df.iterrows():
                    dist = calc_distance_m(lat, lon, float(row["lat"]), float(row["lon"]))
                    if dist <= 10.0:
                        r_dict = row.to_dict()
                        r_dict["distance_m"] = round(dist, 1)
                        nearby_trees.append(r_dict)

            st.markdown("---")
            if nearby_trees:
                st.info(f"🔍 반경 10m 이내에 등록된 나무가 **{len(nearby_trees)}그루** 있습니다.")
                cols = st.columns(min(len(nearby_trees), 3))
                for idx, nt in enumerate(nearby_trees[:3]):
                    with cols[idx]:
                        img_bytes = load_photo_from_b64(nt["ref_photo_id"])
                        if img_bytes:
                            st.image(img_bytes, caption=f"{nt['tree_id']} ({nt['distance_m']}m)\n{nt['site_name']}", use_container_width=True)
                options = ["➕ 신규 수목으로 등록"] + [f"{t['tree_id']} | {t['site_name']} ({t['species']}, {t['distance_m']}m)" for t in nearby_trees]
                selected_option = st.radio("어떤 나무의 기록인가요?", options)
            else:
                st.info("✨ 반경 10m 이내 등록된 나무가 없습니다. **신규 수목**으로 등록됩니다.")
                selected_option = "➕ 신규 수목으로 등록"

        # --- 음성 메모 자동 입력 섹션 ---
        st.markdown("---")
        st.subheader("🎙️ 음성으로 진료 차트 자동 채우기 (선택)")
        if "GEMINI_API_KEY" in st.secrets:
            audio_val = st.audio_input("마이크 버튼을 누르고 현장명, 수종, 흉고, 증상, 처방을 편하게 말씀하세요")
            if audio_val is not None:
                if st.button("✨ AI로 음성 내용 자동 정리하기", type="secondary"):
                    with st.spinner("제미나이가 현장 음성을 듣고 차트를 정리 중..."):
                        try:
                            parsed = analyze_voice_memo(audio_val.getvalue())
                            if parsed.get("site_name"):
                                st.session_state["v_site"] = parsed["site_name"]
                            if parsed.get("species"):
                                st.session_state["v_species"] = parsed["species"]
                            if parsed.get("dbh"):
                                st.session_state["v_dbh"] = parsed["dbh"]
                            if parsed.get("symptoms"):
                                st.session_state["v_symptoms"] = parsed["symptoms"]
                            if parsed.get("treatment"):
                                st.session_state["v_treatment"] = parsed["treatment"]
                            st.success("✅ 아래 입력칸에 자동으로 채워 넣었습니다! 내용만 확인 후 저장하세요.")
                        except Exception as e:
                            st.error(f"음성 분석 중 오류가 발생했습니다: {e}")
        else:
            st.caption("💡 Streamlit Secrets에 GEMINI_API_KEY를 추가하면 음성 자동 입력 기능을 쓸 수 있습니다.")

        st.markdown("---")
        st.subheader("2. 진단 및 처방 내용 입력")
        with st.form("record_form"):
            is_new = (selected_option == "➕ 신규 수목으로 등록")
            if is_new:
                c1, c2 = st.columns(2)
                site_name = c1.text_input("현장명 / 고객명", value=st.session_state["v_site"], placeholder="예: 칠곡 동명면 OOO 전원주택")
                species = c2.text_input("수종", value=st.session_state["v_species"])
            else:
                target_tree_id = selected_option.split(" | ")[0]
                st.write(f"선택된 수목 고유번호: **`{target_tree_id}`**")

            c3, c4 = st.columns(2)
            visit_date = c3.date_input("방문 일자", datetime.now())
            dbh = c4.text_input("흉고직경 (cm)", value=st.session_state["v_dbh"], placeholder="예: 28cm")
            symptoms = st.text_area("진단 소견 (증상)", value=st.session_state["v_symptoms"], placeholder="예: 남쪽 하단 가지 잎마름 경미")
            treatment = st.text_area("처방 및 방제 내역", value=st.session_state["v_treatment"], placeholder="예: 솔키퍼 수간주사 2병 시공")

            if st.form_submit_button("💾 클라우드에 저장하기", type="primary"):
                with st.spinner("구글 시트에 사진과 기록을 저장 중..."):
                    photo_b64 = compress_photo_to_b64(file_bytes)

                    if is_new:
                        year = datetime.now().year
                        tree_id = f"BN-{year}-{len(trees_df) + 1:04d}"
                        ws_trees.append_row([tree_id, site_name, species, lat, lon, photo_b64, str(visit_date)])
                    else:
                        tree_id = target_tree_id

                    ws_hist.append_row([tree_id, str(visit_date), dbh, symptoms, treatment, photo_b64])

                st.session_state["v_site"] = ""
                st.session_state["v_species"] = "소나무"
                st.session_state["v_dbh"] = ""
                st.session_state["v_symptoms"] = ""
                st.session_state["v_treatment"] = ""
                st.session_state["flash_msg"] = f"✅ 클라우드 저장 완료! (수목 ID: {tree_id})"
                st.rerun()

with tab2:
    if trees_df.empty:
        st.info("아직 등록된 수목이 없습니다. 첫 번째 탭에서 현장 사진을 올려 등록해 보세요!")
    else:
        search_query = st.text_input(
            "🔍 수목 검색 (현장명, 고객명, 수종, 고유번호)",
            placeholder="예: 칠곡, 소나무, BN-2026-0001"
        ).strip()

        if search_query:
            mask = (
                trees_df["site_name"].astype(str).str.contains(search_query, case=False, na=False) |
                trees_df["species"].astype(str).str.contains(search_query, case=False, na=False) |
                trees_df["tree_id"].astype(str).str.contains(search_query, case=False, na=False)
            )
            filtered_df = trees_df[mask]
            st.caption(f"🔎 '{search_query}' 검색 결과: 총 **{len(filtered_df)}그루**")
        else:
            filtered_df = trees_df

        if filtered_df.empty:
            st.warning(f"'{search_query}'에 해당하는 수목이 없습니다. 다른 검색어를 입력해 보세요.")
        else:
            st.subheader("🗺️ 등록 수목 위치 현황")
            map_df = filtered_df[["lat", "lon"]].astype(float)
            st.map(map_df)

            st.markdown("---")
            st.subheader("📋 수목별 상세 진료 차트")
            tree_labels = [f"{r['tree_id']} | {r['site_name']} ({r['species']})" for _, r in filtered_df.iterrows()]
            chosen = st.selectbox("조회할 수목을 선택하세요", tree_labels)
            chosen_id = chosen.split(" | ")[0]
            tree_info = filtered_df[filtered_df["tree_id"] == chosen_id].iloc[0]

            c_ref, c_meta = st.columns([1, 2])
            with c_ref:
                ref_bytes = load_photo_from_b64(tree_info["ref_photo_id"])
                if ref_bytes:
                    st.image(ref_bytes, caption="최초 기준 사진 (지문)", use_container_width=True)
            with c_meta:
                st.markdown(f"### 🌲 {tree_info['site_name']} — {tree_info['species']}")
                st.write(f"- **고유번호:** `{tree_info['tree_id']}`")
                st.write(f"- **GPS 좌표:** `{tree_info['lat']}, {tree_info['lon']}`")
                st.write(f"- **최초 등록일:** {tree_info['created_at']}")

            hist_records = ws_hist.get_all_records()
            if hist_records:
                hist_df = pd.DataFrame(hist_records)
                hist_df["sheet_row"] = range(2, len(hist_df) + 2)
                sub_hist = hist_df[hist_df["tree_id"] == chosen_id].iloc[::-1]

                st.markdown("#### 📅 누적 진료 기록")
                for _, h in sub_hist.iterrows():
                    row_num = int(h["sheet_row"])
                    with st.expander(f"📌 {h['visit_date']} | 흉고: {h['dbh']} | {str(h['treatment'])[:30]}", expanded=True):
                        hc1, hc2 = st.columns([1, 3])
                        with hc1:
                            h_bytes = load_photo_from_b64(h["photo_id"])
                            if h_bytes:
                                st.image(h_bytes, use_container_width=True)
                        with hc2:
                            st.write(f"**진단 소견:** {h['symptoms']}")
                            st.write(f"**처방 내역:** {h['treatment']}")

                        if st.checkbox("✏️ 이 기록 수정 / 삭제하기", key=f"chk_{row_num}"):
                            try:
                                default_date = datetime.strptime(str(h["visit_date"]), "%Y-%m-%d").date()
                            except Exception:
                                default_date = datetime.now().date()

                            with st.form(key=f"edit_form_{row_num}"):
                                ec1, ec2 = st.columns(2)
                                new_date = ec1.date_input("방문 일자", value=default_date)
                                new_dbh = ec2.text_input("흉고직경 (cm)", value=str(h["dbh"]))
                                new_symptoms = st.text_area("진단 소견 (증상)", value=str(h["symptoms"]))
                                new_treatment = st.text_area("처방 및 방제 내역", value=str(h["treatment"]))

                                if st.form_submit_button("💾 수정 내용 저장", type="primary"):
                                    with st.spinner("수정 내용을 구글 시트에 반영 중..."):
                                        ws_hist.update(
                                            range_name=f"B{row_num}:E{row_num}",
                                            values=[[str(new_date), new_dbh, new_symptoms, new_treatment]]
                                        )
                                    st.session_state["flash_msg"] = f"✅ {new_date} 진료 기록이 수정되었습니다."
                                    st.rerun()

                            if st.button("🗑️ 이 기록 완전히 삭제하기", key=f"del_{row_num}"):
                                with st.spinner("구글 시트에서 기록 삭제 중..."):
                                    ws_hist.delete_rows(row_num)
                                st.session_state["flash_msg"] = "🗑️ 선택한 진료 기록이 삭제되었습니다."
                                st.rerun()
