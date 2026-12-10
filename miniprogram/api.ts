import { apiOrigin } from "./config";

type Method = "GET" | "POST" | "DELETE";
const storageKey = "linguaspark.review.session";
let loginInFlight: Promise<string> | undefined;

class ApiError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

function request<T extends object>(path: string, method: Method, data?: object, token?: string): Promise<T> {
  if (apiOrigin === "https://review.example.com") {
    return Promise.reject(new Error("请先配置复习服务地址。"));
  }
  return new Promise((resolve, reject) => {
    wx.request<T>({
      url: apiOrigin + path,
      method,
      data,
      timeout: 10000,
      header: token ? { Authorization: "Bearer " + token } : {},
      success(response) {
        if (response.statusCode >= 200 && response.statusCode < 300) {
          resolve(response.data);
          return;
        }
        const body = response.data as { detail?: unknown } | null;
        const detail = typeof body?.detail === "string" ? body.detail : "请求未完成，请稍后重试。";
        reject(new ApiError(response.statusCode, detail));
      },
      fail: () => reject(new Error("无法连接复习服务，请检查网络后重试。")),
    });
  });
}

async function session(): Promise<string> {
  const cached = wx.getStorageSync(storageKey);
  if (typeof cached === "string" && cached) return cached;
  if (!loginInFlight) {
    loginInFlight = new Promise<string>((resolve, reject) => {
      wx.login({
        success: ({ code }) => code ? resolve(code) : reject(new Error("微信登录未完成，请重试。")),
        fail: () => reject(new Error("微信登录未完成，请重试。")),
      });
    }).then(async (code) => {
      const response = await request<{ token: string }>("/v1/login", "POST", { code });
      wx.setStorageSync(storageKey, response.token);
      return response.token;
    }).finally(() => { loginInFlight = undefined; });
  }
  return loginInFlight;
}

export async function reviewRequest<T extends object>(path: string, method: Method = "GET", data?: object): Promise<T> {
  const token = await session();
  try {
    return await request<T>(path, method, data, token);
  } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 401) throw error;
    if (wx.getStorageSync(storageKey) === token) wx.removeStorageSync(storageKey);
    return request<T>(path, method, data, await session());
  }
}
