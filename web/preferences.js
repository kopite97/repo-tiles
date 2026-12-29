// The storage getter itself can throw in third-party frames.
export function preferenceStore(getStorage=()=>window.localStorage) {
  const temporary = new Map();
  let blocked = false;
  return {
    get blocked() {return blocked},
    read(key) {
      if(!blocked) {
        try {
          const raw = getStorage().getItem(key);
          if(raw===null) return {};
          try {return JSON.parse(raw) ?? {}} catch {return {}}
        } catch {blocked=true}
      }
      return temporary.get(key) ?? {};
    },
    save(key, values) {
      temporary.set(key,values);
      if(blocked) return;
      try {
        if(Object.keys(values).length) getStorage().setItem(key,JSON.stringify(values));
        else getStorage().removeItem(key);
      } catch {blocked=true}
    }
  };
}
