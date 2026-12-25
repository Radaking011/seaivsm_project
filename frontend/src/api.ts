export type User = { username: string; role: string };
export type ClassName = "VA" | "NNVA" | "NVA" | "UNKNOWN";

export type Total = { value: number | null; status: string; reason: string };

export type Operation = {
  number: number;
  name: string;
  code: string;
  cycle_minutes: number | null;
  cycle_status: string;
  wait_minutes: number | null;
  wait_status: string;
  value_classification: ClassName;
  classification_source: string;
  safety_critical: boolean;
  details: Record<string, any>;
};

export type ProcessData = {
  operations: Operation[];
  totals: Record<string, Total>;
  history: { at: string; user: string; item: string; from: string; to: string }[];
  future: { operations: Operation[]; totals: Record<string, Total> } | null;
};

export type Analysis = {
  kind: "log" | "process" | "measurement";
  measurement?: { rows: number; time_column: string | null; columns: any[]; correlations: any[] };
  warnings: string[];
  process?: ProcessData;
  filename: string;
  ok: boolean;
  validation: {
    total_records: number;
    accepted_count: number;
    warning_count: number;
    rejected_count: number;
    records: { row_index: number; severity: string; field: string | null; issue_type: string; message: string }[];
  };
  summary: Record<string, number | null>;
  orders: Record<string, any>[];
  activities: Record<string, any>[];
  events: Record<string, any>[];
  classification: { name: ClassName; count: number; minutes: number }[];
  families: string[];
  cases: string[];
};

export type Finding = {
  activity: string;
  category: string;
  observed_value: number;
  evidence_level: string;
  reason: string;
  recommended_investigation: string;
  interpretation_limitation: string;
};

export type Vsm = {
  nodes: Record<string, any>[];
  transitions: { median_waiting_time_minutes: number | null }[];
  timeline: Record<string, any>;
  bottlenecks: Finding[];
};

export type FoundStep = { name: string; minutes: number | null; code?: string; details?: Record<string, any> };

export type Preview = {
  notes: string[];
  suggestions: Record<string, { column: string; reason: string }>;
  steps: FoundStep[];
  columns: string[];
  rows: Record<string, unknown>[];
  mapping: Record<string, string>;
};

export const PICTURE_TYPES = ".png,.jpg,.jpeg,.jfif,.bmp,.gif,.tif,.tiff,.webp,.avif,.heic,.heif,.ico,.ppm";
export const TABLE_TYPES = ".csv,.tsv,.txt,.xlsx,.xls";
export const DOCUMENT_TYPES = ".pdf,.docx,.doc";

export class ApiError extends Error {
  constructor(message: string, public status: number) {
    super(message);
  }
}

export async function api<T>(path: string, body?: FormData | object | null, post = body !== undefined): Promise<T> {
  const isForm = body instanceof FormData;
  const response = await fetch(`/api${path}`, {
    method: post ? "POST" : "GET",
    headers: {
      "X-Requested-With": "vsm",
      ...(body && !isForm ? { "Content-Type": "application/json" } : {}),
    },
    body: isForm ? body : body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = typeof data?.detail === "string" ? data.detail : "The server could not complete the request.";
    throw new ApiError(detail, response.status);
  }
  return data as T;
}

export const minutes = (value: number | null | undefined) =>
  value == null ? "—" : value >= 60 ? `${Math.floor(value / 60)}h ${Math.round(value % 60)}m` : `${Math.round(value * 10) / 10}m`;

export const percent = (value: number | null | undefined) => (value == null ? "—" : `${value.toFixed(1)}%`);
