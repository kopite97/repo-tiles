const paths = {
  plus:'M12 5v14M5 12h14',
  close:'M5 5l14 14M19 5L5 19',
  arrow:'M4 12h16m-7-7 7 7-7 7',
  upRight:'M5 19 19 5M6 5h13v13',
  repo:'M5 20V5a2 2 0 0 1 2-2h12v15H7a2 2 0 0 0 0 4h12v-4M9 6v7l2.5-2 2.5 2V6',
  git:'M6 3v12m0 6a3 3 0 1 0 0-6 3 3 0 1 0 0 6Zm3-4c5 0 9-2 9-8m0 0a3 3 0 1 0 0-6 3 3 0 1 0 0 6Z',
  copy:'M10 9h10v12H10zM14 5V3H4v12h2',
  check:'m5 12 4 4L19 6',
  code:'M7 7l-5 5 5 5M17 7l5 5-5 5M14 4l-4 16',
  link:'M9 15l6-6m-4-2 3-3a4.25 4.25 0 0 1 6 6l-3 3M7 11l-3 3a4.25 4.25 0 0 0 6 6l3-3',
  desktop:'M2 4h20v13H2zM12 17v4m-5 0h10',
  phone:'M8 2h8a2 2 0 0 1 2 2v16a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2ZM11 19h2',
  search:'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6',
  logout:'M10 4H4v16h6m-1-8h12m-5-5 5 5-5 5',
  layers:'M12 3 2 8l10 5 10-5-10-5ZM2 12l10 5 10-5M2 16l10 5 10-5',
  locks:'M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3M12 14v3',
  grid:'M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z',
  eye:'M2 12q10-16 20 0-10 16-20 0ZM15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0Z',
  tune:'M4 7h9m4 0h3M4 17h3m4 0h9M17 7a2 2 0 1 1-4 0 2 2 0 1 1 4 0ZM11 17a2 2 0 1 1-4 0 2 2 0 1 1 4 0Z',
  doc:'M5 2h9l5 5v15H5zM14 2v6h5M9 12h6m-6 4h6'
};
export function icon(name){
  return `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[name]}"/></svg>`;
}
export const brand = '<span class="brand"><img alt="" src="/embed/assets/tiles.svg">RepoTiles</span>';
export const esc = value => String(value).replace(/[&<>"']/g, s =>
  ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[s]));
