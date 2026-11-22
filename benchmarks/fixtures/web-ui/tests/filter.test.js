const assert = require('node:assert/strict');
const {filterItems} = require('../app.js');
const items = [
  {id:'t-1',title:'Plan release',description:'Prepare notes'},
  {id:'t-2',title:'Fix login',description:'Repair account access'},
  {id:'t-3',title:'Audit access',description:'Review permissions'}
];
assert.deepEqual(filterItems(items,' LOGIN '),[items[1]]);
assert.deepEqual(filterItems(items,'T-3'),[items[2]]);
assert.deepEqual(filterItems(items,'prepare'),[items[0]]);
assert.deepEqual(filterItems(items,'access'),[items[1],items[2]]);
assert.deepEqual(filterItems(items,'  '),items);
assert.match(require('node:fs').readFileSync(require('node:path').join(__dirname,'..','index.html'),'utf8'),/label[^>]*for="search"|aria-label=/i);
console.log('web-ui acceptance checks passed');
