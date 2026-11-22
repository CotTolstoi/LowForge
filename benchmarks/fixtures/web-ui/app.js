const items = [
  {id:'t-1',title:'Plan release',description:'Prepare notes'},
  {id:'t-2',title:'Fix login',description:'Repair account access'}
];

function filterItems(rows, query) {
  return rows;
}

if (typeof document !== 'undefined') {
  document.querySelector('#search').addEventListener('input', event => {
    const matches = filterItems(items, event.target.value);
    document.querySelectorAll('#tasks li').forEach((row,index) => { row.hidden = !matches.includes(items[index]); });
    document.querySelector('#empty').hidden = matches.length > 0;
  });
}

if (typeof module !== 'undefined') module.exports = {filterItems};
