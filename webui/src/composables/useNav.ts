import { ref } from "vue";

/**
 * 主界面左侧导航的「当前页」（ADR-0018）。
 *
 * 用轻量本地状态而不是 vue-router：桌面单窗口、6 个固定页、没有 URL 需求，
 * 引入路由库只会增加复杂度。页面组件各自读 `activePage` 决定显隐。
 *
 * 新增页面（如 YS-27 的 `workbench`）直接加到这个联合类型里，不要用类型断言绕过。
 */
export type PageKey =
  | "home"
  | "operation"
  | "jobs"
  | "workbench"
  | "review"
  | "stats"
  | "settings";

// 启动页仍是「操作」：引导、首启向导、日志定位都按它写；首页（YS-20）是
// 三块只读视图，从导航首项进入，不抢启动页（切启动页要另开工单验证全流程）。
const activePage = ref<PageKey>("operation");

export function useNav() {
  function setPage(p: PageKey) {
    activePage.value = p;
  }
  return { activePage, setPage };
}
