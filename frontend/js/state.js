// Shared mutable app state & shell hooks.
export const app = {
  user: null,
  profile: null,
  manager: null,
  departments: [],
  config: { allow_signup: false },
  navigate: (hash) => { location.hash = hash; },
  setPageHeading: () => {},
  refreshHeader: () => {},
  refreshNotifications: () => {},
  isStaff: () => !!app.user && (app.user.role === "hr_admin" || app.user.role === "dept_hr" || app.user.role === "manager"),
  isHrAdmin: () => !!app.user && app.user.role === "hr_admin",
  isDeptHr: () => !!app.user && app.user.role === "dept_hr",
  isHrOrAdmin: () => !!app.user && (app.user.role === "hr_admin" || app.user.role === "dept_hr"),
};
