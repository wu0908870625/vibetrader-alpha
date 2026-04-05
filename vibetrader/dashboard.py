"""
Streamlit dashboard — dark theme, manual refresh, 4-layer info hierarchy.
Layer 1: Header (系統狀態 + 最後更新)
Layer 2: PnL + 持倉
Layer 3: 分析 (勝率趨勢, 信心分佈, Config 比較)
Layer 4: Footer (決策日誌)
"""

import time
from datetime import datetime, timezone, timedelta

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from vibetrader.decision_log import get_stats, list_log_files, read_log
from vibetrader.shared_state import safe_read, STATE_PATH

UTC8 = timezone(timedelta(hours=8))

# -- Page config --
st.set_page_config(
    page_title="VibeTrader",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# Dark theme overrides
st.markdown("""
<style>
    .stApp { background-color: #0e1117; }
    .profit { color: #00d26a; }
    .loss { color: #ff4b4b; }
    .warning { color: #ffa726; }
    .info { color: #4fc3f7; }
    .metric-value { font-family: 'SF Mono', 'Fira Code', monospace; font-size: 1.5em; }
</style>
""", unsafe_allow_html=True)


def load_data():
    """Load all data sources."""
    state = safe_read(STATE_PATH)
    stats = get_stats()
    records = read_log()
    return state, stats, records


# -- Layer 1: Header --
def render_header(state: dict):
    col1, col2, col3 = st.columns([3, 1, 1])

    with col1:
        st.title("📈 VibeTrader")

    with col2:
        if st.button("🔄 刷新"):
            st.rerun()

    with col3:
        st.caption(f"最後更新: {datetime.now(UTC8).strftime('%H:%M:%S')}")

    # Watchdog status bar
    heartbeat = state.get("watchdog_heartbeat", 0)
    hb_age = time.time() - heartbeat if heartbeat else float("inf")
    paused = state.get("paused", False)

    cols = st.columns(3)
    with cols[0]:
        if hb_age < 30:
            st.success("看門狗: ✅ 運行中")
        elif hb_age < 120:
            st.warning("看門狗: ⚠️ 心跳延遲")
        else:
            st.error("看門狗: ❌ 未啟動")

    with cols[1]:
        if paused:
            st.warning("交易: ⏸ 已暫停")
        else:
            st.success("交易: ▶️ 運行中")

    with cols[2]:
        emergency = state.get("emergency_sold", False)
        if emergency:
            st.error("🔴 緊急平倉已觸發")
        else:
            st.success("斷路器: 正常")


# -- Layer 2: PnL + Positions --
def render_positions(state: dict, stats: dict):
    st.subheader("💰 持倉")

    positions = state.get("positions", {})

    if not positions:
        st.info("📭 目前無持倉")
    else:
        for pair, info in positions.items():
            if not isinstance(info, dict):
                continue

            side = info.get("side", "?").upper()
            entry = info.get("entry_price", 0)
            conf = info.get("confidence", 0)
            size = info.get("size_pct", 0)

            side_emoji = "📈" if side == "LONG" else "📉"
            col1, col2, col3, col4 = st.columns(4)
            col1.metric(f"{side_emoji} {pair}", f"{side}")
            col2.metric("入場價", f"{entry:,.2f}")
            col3.metric("倉位", f"{size}%")
            col4.metric("信心", f"{conf:.2f}")

    # Stats row
    st.divider()
    col1, col2, col3, col4 = st.columns(4)
    col1.metric("總決策", stats["total"])
    col2.metric("接受", stats["accepted"])
    col3.metric("拒絕", stats["rejected"])

    actions = stats.get("actions", {})
    action_text = " | ".join(f"{k}: {v}" for k, v in actions.items()) or "—"
    col4.metric("動作分佈", action_text)


# -- Layer 3: Analytics --
def render_analytics(records: list[dict]):
    st.subheader("📊 分析")

    if len(records) < 10:
        st.info("需至少 10 筆決策才能顯示分析圖表")
        return

    df = pd.DataFrame(records)
    df["ts"] = pd.to_datetime(df["ts"])

    tab1, tab2 = st.tabs(["信心分佈", "決策時間線"])

    with tab1:
        # Confidence distribution
        accepted = df[df["validation"] == "accepted"]
        if not accepted.empty and "parsed" in accepted.columns:
            confidences = accepted["parsed"].apply(
                lambda x: x.get("confidence", 0) if isinstance(x, dict) else 0
            )
            fig = px.histogram(
                confidences,
                nbins=20,
                title="Claude 決策信心分佈",
                labels={"value": "信心", "count": "次數"},
                template="plotly_dark",
                color_discrete_sequence=["#4fc3f7"],
            )
            st.plotly_chart(fig, use_container_width=True)
        else:
            st.info("需至少 10 筆接受的決策才能顯示分佈")

    with tab2:
        # Decision timeline
        fig = go.Figure()

        for action, color in [("BUY", "#00d26a"), ("SELL", "#ff4b4b"), ("HOLD", "#4fc3f7")]:
            mask = df["parsed"].apply(
                lambda x: x.get("action") == action if isinstance(x, dict) else False
            )
            subset = df[mask]
            if not subset.empty:
                fig.add_trace(go.Scatter(
                    x=subset["ts"],
                    y=subset["parsed"].apply(
                        lambda x: x.get("confidence", 0) if isinstance(x, dict) else 0
                    ),
                    mode="markers",
                    name=action,
                    marker=dict(color=color, size=8),
                ))

        fig.update_layout(
            title="決策時間線",
            xaxis_title="時間",
            yaxis_title="信心",
            template="plotly_dark",
        )
        st.plotly_chart(fig, use_container_width=True)


# -- Layer 4: Decision Log --
def render_log(records: list[dict]):
    st.subheader("📋 決策日誌")

    # Month selector
    log_files = list_log_files()
    if not log_files:
        st.info("尚無決策日誌")
        return

    if not records:
        st.info("本月尚無決策記錄")
        return

    # Show last 20 records in table
    display_records = []
    for r in reversed(records[-20:]):
        parsed = r.get("parsed", {}) or {}
        display_records.append({
            "時間": r.get("ts", "")[:19],
            "幣對": r.get("pair", ""),
            "動作": parsed.get("action", "—"),
            "信心": f"{parsed.get('confidence', 0):.2f}" if parsed else "—",
            "驗證": r.get("validation", ""),
            "拒絕原因": r.get("reject_reason", "") or "",
        })

    st.dataframe(pd.DataFrame(display_records), use_container_width=True, hide_index=True)


# -- Main --
def main():
    state, stats, records = load_data()
    render_header(state)
    render_positions(state, stats)
    render_analytics(records)
    render_log(records)


if __name__ == "__main__":
    main()
