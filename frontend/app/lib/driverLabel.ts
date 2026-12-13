import i18n from "i18next";

const labelKeys = new Map([
  ["ray", "inference.planes.driver_label.ray"],
  ["vllm-metal", "inference.planes.driver_label.vllm-metal"],
]);

export function driverLabel(key: string): string {
  const labelKey = labelKeys.get(key);
  return labelKey === undefined ? key : i18n.t(labelKey);
}
