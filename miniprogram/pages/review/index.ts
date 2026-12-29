import { reviewRequest } from "../../api";
import { apiOrigin } from "../../config";
import { scannedPairCode } from "../../pairing";

interface Card {
  instance_id: string;
  round_id: string;
  front: string;
  answer: string;
  cloze: boolean;
}

interface DueResponse {
  cards: Card[];
  total: number;
}

interface ReviewResponse {
  applied: boolean;
  state: { schedule: { due_at: number } | null } | null;
}

interface PairIntent {
  mode: "bind" | "restore";
  replaces_desktop: boolean;
}

interface PairClaim extends PairIntent {
  verification_code: string;
}

type Rating = "again" | "hard" | "good";

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "操作未完成，请重试。";
}

Page({
  data: {
    card: null as Card | null,
    total: 0,
    revealed: false,
    busy: false,
    loaded: false,
    showPair: false,
    serviceOrigin: apiOrigin,
    code: "",
    verificationCode: "",
    restorePair: false,
    feedback: "",
    error: "",
    retry: "" as Rating | "",
  },

  onShow() {
    void this.refresh();
  },

  async onPullDownRefresh() {
    try {
      await this.refresh();
    } finally {
      wx.stopPullDownRefresh();
    }
  },

  async loadQueue() {
    const result = await reviewRequest<DueResponse>("/v1/due");
    this.setData({
      card: result.cards[0] || null,
      total: result.total,
      revealed: false,
      loaded: true,
      retry: "",
    });
  },

  async refresh() {
    if (this.data.busy) return;
    this.setData({ busy: true, error: "" });
    try {
      await this.loadQueue();
    } catch (error) {
      this.setData({ error: errorMessage(error) });
    } finally {
      this.setData({ busy: false });
    }
  },

  reveal() {
    this.setData({ revealed: true });
  },

  async rate(event: WechatMiniprogram.TouchEvent) {
    const { card, revealed, busy, retry } = this.data;
    const rating = event.currentTarget.dataset.rating as Rating;
    if (!card || !revealed || busy || (retry && retry !== rating)) return;
    this.setData({ busy: true, error: "", feedback: "", retry: rating });
    try {
      const result = await reviewRequest<ReviewResponse>("/v1/reviews", "POST", {
        instance_id: card.instance_id,
        round_id: card.round_id,
        rating,
      });
      const nextDue = result.state?.schedule?.due_at;
      const next = nextDue ? new Date(nextDue * 1000).toLocaleString("zh-CN") : "";
      this.setData({
        card: null,
        revealed: false,
        loaded: false,
        retry: "",
        feedback: result.applied ? (next ? "下次复习 " + next : "复习已记录。") : "这张卡已在另一端更新。",
      });
      await this.loadQueue();
    } catch (error) {
      this.setData({ error: errorMessage(error) });
    } finally {
      this.setData({ busy: false });
    }
  },

  togglePair() {
    this.setData({ showPair: !this.data.showPair });
  },

  inputCode(event: WechatMiniprogram.Input) {
    this.setData({ code: event.detail.value.trim(), verificationCode: "", error: "" });
  },

  async scanPair() {
    if (this.data.busy) return;
    this.setData({ busy: true, error: "" });
    try {
      const scanned = await wx.scanCode({ onlyFromCamera: true, scanType: ["qrCode"] });
      const code = scannedPairCode(scanned.result, apiOrigin);
      if (!code) {
        this.setData({ error: "请扫描与当前同步服务地址一致的配对二维码。" });
        return;
      }
      this.setData({ code, showPair: true, verificationCode: "" });
    } catch (error) {
      const message = error && typeof error === "object" && "errMsg" in error ? String(error.errMsg) : "";
      if (!/\bcancel\b/i.test(message)) {
        this.setData({ error: "暂时无法扫码，可以手动输入电脑上的配对码。" });
      }
    } finally {
      this.setData({ busy: false });
    }
  },

  async pair() {
    if (this.data.busy) return;
    const code = this.data.code.toLowerCase();
    if (!/^[0-9a-f]{12}$/.test(code)) {
      this.setData({ error: "请输入电脑上的 12 位配对码。" });
      return;
    }
    this.setData({ busy: true, error: "", feedback: "", verificationCode: "" });
    try {
      const intent = await reviewRequest<PairIntent>("/v1/pairs/inspect", "POST", { code });
      if (intent.replaces_desktop) {
        const { confirm } = await wx.showModal({
          title: "更换同步电脑",
          content: "完成绑定后，旧电脑将断开。云端词卡和复习进度会保留。",
          confirmText: "确认换机",
        });
        if (!confirm) return;
      }
      const claim = await reviewRequest<PairClaim>("/v1/pairs/claim", "POST", {
        code, confirm_replace: intent.replaces_desktop,
      });
      if (!/^\d{6}$/.test(claim.verification_code)) {
        throw new Error("同步服务未返回有效的核对码，请重试。");
      }
      this.setData({
        code: "",
        showPair: true,
        verificationCode: claim.verification_code,
        restorePair: claim.mode === "restore",
      });
    } catch (error) {
      this.setData({ error: errorMessage(error) });
    } finally {
      this.setData({ busy: false });
    }
  },

  async revoke() {
    const { confirm } = await wx.showModal({
      title: "暂停电脑同步",
      content: "已同步的词卡仍可复习。原电脑需要重新配对才能继续同步。",
      confirmText: "暂停同步",
    });
    if (!confirm || this.data.busy) return;
    this.setData({ busy: true, error: "", feedback: "" });
    try {
      await reviewRequest("/v1/desktop", "DELETE");
      this.setData({ feedback: "已暂停电脑同步。", showPair: false, verificationCode: "" });
    } catch (error) {
      this.setData({ error: errorMessage(error) });
    } finally {
      this.setData({ busy: false });
    }
  },
});
