import React, { useState } from "react";
import Overview from "./pages/Overview.jsx";
import Predictions from "./pages/Predictions.jsx";
import Sectors from "./pages/Sectors.jsx";
import Quality from "./pages/Quality.jsx";
import Volatility from "./pages/Volatility.jsx";
import Fusion from "./pages/Fusion.jsx";
import Anomalies from "./pages/Anomalies.jsx";
import Blindspot from "./pages/Blindspot.jsx";   // 少数面发现（L0 阅读线索；CL-20261116-01）
import V5xLiveBacktest from "./pages/V5xLiveBacktest.jsx";  // V5X live-like 回测（CL-20261117-03）
import { login } from "./api.jsx";

const TABS = [
  { key: "overview", label: "品种总览", comp: Overview },
  { key: "predictions", label: "预测详情", comp: Predictions },
  { key: "sectors", label: "大类热力图", comp: Sectors },
  { key: "volatility", label: "波动率", comp: Volatility },
  { key: "quality", label: "数据质量", comp: Quality },
  { key: "anomalies", label: "异常工单", comp: Anomalies },
  { key: "fusion", label: "融合信号", comp: Fusion },
  { key: "v5x_live_bt", label: "V5X实盘回测", comp: V5xLiveBacktest },
  { key: "blindspot", label: "少数面发现", comp: Blindspot },
];

export default function App() {
  const [tab, setTab] = useState("overview");
  const [authed, setAuthed] = useState(true);   // 先假定已登录，遇 401 再弹登录
  const [keyInput, setKeyInput] = useState("");
  const [loginMsg, setLoginMsg] = useState("");

  const Active = TABS.find((t) => t.key === tab).comp;

  // 全局监听：任一页面请求遇 401/403 未鉴权时，回落登录界面
  React.useEffect(() => {
    function onAuthRequired() { setAuthed(false); }
    window.addEventListener("qhyc:auth-required", onAuthRequired);
    return () => window.removeEventListener("qhyc:auth-required", onAuthRequired);
  }, []);

  async function doLogin(e) {
    e.preventDefault();
    setLoginMsg("");
    try {
      await login(keyInput.trim());
      setAuthed(true);
      setKeyInput("");
    } catch (err) {
      setLoginMsg(err.message || "登录失败");
    }
  }

  // 全局监听：任一页面请求遇 401/403 未鉴权时，回落登录界面
  if (!authed) {
    return (
      <>
        <h1>期货预测平台</h1>
        <div className="login-box">
          <p>请登录后访问看板（API Key 仅用于换取会话，不落浏览器）</p>
          <form onSubmit={doLogin}>
            <input
              type="password"
              value={keyInput}
              autoComplete="off"
              placeholder="请输入 API Key"
              onChange={(e) => setKeyInput(e.target.value)}
            />
            <button type="submit">登录</button>
          </form>
          {loginMsg && <div className="login-err">{loginMsg}</div>}
        </div>
      </>
    );
  }

  return (
    <>
      <h1>期货预测平台</h1>
      <div className="small">
        M5 看板 · 全部涨跌幅度为<span className="badge caliber">收盘价口径</span>（§17）
      </div>
      <div className="tabs">
        {TABS.map((t) => (
          <button
            key={t.key}
            className={tab === t.key ? "active" : ""}
            onClick={() => setTab(t.key)}
          >
            {t.label}
          </button>
        ))}
      </div>
      <Active />
    </>
  );
}
