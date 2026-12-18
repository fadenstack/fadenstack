import { useEffect, useState } from "react";

import { auth } from "~/api/auth";

/**
 * Whether the signed-in person holds the administrator right (superuser).
 *
 * Unknown counts as not a superuser, so what only a superuser may set stays
 * locked until the answer is in. The server checks it again on every save.
 */
export function useIsSuperuser(): boolean {
  const [superuser, setSuperuser] = useState(false);
  useEffect(() => {
    let live = true;
    auth.me().then(
      (u) => live && setSuperuser(u.is_superuser),
      () => undefined,
    );
    return () => {
      live = false;
    };
  }, []);
  return superuser;
}
