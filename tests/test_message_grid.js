// Run with: node --test tests/test_message_grid.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function initGrid() {
    let config;
    const element = {
        data: () => undefined,
        kendoGrid: options => { config = options; },
        on: () => {},
        keydown: () => {}
    };
    const jquery = () => element;
    jquery.fn = {};
    const context = {
        window: { optimize_grid: () => {} },
        document: {},
        $: jquery,
        jQuery: jquery,
        api_base_url: '',
        kendo: {
            htmlEncode: value => value.replace(/[&<>"']/g, char => ({
                '&': '&amp;', '<': '&lt;', '>': '&gt;',
                '"': '&quot;', "'": '&#39;'
            })[char])
        }
    };
    vm.runInNewContext(
        fs.readFileSync(path.join(__dirname, '../html/campaigns/js/message-grid.js'), 'utf8'),
        context
    );
    context.window.initMessageGrid(1);
    return config;
}

test('reply column is next to message, with typed fields', () => {
    const grid = initGrid();
    const messageIndex = grid.columns.findIndex(column => column.field === 'text');
    assert.equal(grid.columns[messageIndex + 1].field, 'reply_text');
    assert.equal(grid.dataSource.schema.model.fields.reply_text.type, 'string');
    assert.equal(grid.dataSource.schema.model.fields.reply_ts.type, 'date');
});

test('reply and message inherit the same default string filters', () => {
    const grid = initGrid();
    const message = grid.columns.find(column => column.field === 'text');
    const reply = grid.columns.find(column => column.field === 'reply_text');
    assert.equal(grid.filterable.extra, false);
    assert.equal(message.filterable, undefined);
    assert.equal(reply.filterable, message.filterable);
    assert.equal(grid.dataSource.schema.model.fields.reply_text.type,
        grid.dataSource.schema.model.fields.text.type);
});

test('reply template handles absent replies', () => {
    const column = initGrid().columns.find(column => column.field === 'reply_text');
    assert.equal(column.template({reply_text: null}), '');
    assert.equal(column.template({}), '');
});

test('reply template escapes HTML and tooltip attributes without losing newlines', () => {
    const column = initGrid().columns.find(column => column.field === 'reply_text');
    const reply = '<img src=x onerror=alert(1)>\n" onmouseover="alert(2) & 👍';
    const rendered = column.template({reply_text: reply});
    assert.ok(!rendered.includes('<img'));
    assert.ok(!rendered.includes('" onmouseover="'));
    assert.ok(rendered.includes('&lt;img'));
    assert.ok(rendered.includes('&quot;'));
    assert.ok(rendered.includes('&amp;'));
    assert.ok(rendered.includes('\n'));
    assert.ok(rendered.includes('👍'));
    assert.ok(rendered.includes('title="'));
});
