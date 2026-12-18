// Shared mutable app state & shell hooks.
export const app = {
  user: null,
  profile: null,
  manager: null,
  config: { allow_signup: true },
  navigate: (hash) => { location.hash = hash; },
  setPageHeading: () => {},
  refreshHeader: () => {},
  refreshNotifications: () => {},
  isStaff: () => !!app.user && (app.user.role === "hr" || app.user.role === "manager"),
};
