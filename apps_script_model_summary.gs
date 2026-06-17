function normalizeText(value) {
  return String(value || '').toLowerCase().replace(/[\s\-_.+/()[\]]+/g, '');
}

function jsonResponse(data, callback) {
  var result = JSON.stringify(data);

  if (callback) {
    return ContentService
      .createTextOutput(callback + '(' + result + ')')
      .setMimeType(ContentService.MimeType.JAVASCRIPT);
  }

  return ContentService
    .createTextOutput(result)
    .setMimeType(ContentService.MimeType.JSON);
}

function rowsToObjects(values) {
  if (values.length <= 1) return [];

  var headers = values[0];
  var rows = [];

  for (var r = 1; r < values.length; r++) {
    var row = values[r];
    var obj = {};
    headers.forEach(function(header, i) {
      obj[header] = row[i];
    });
    rows.push(obj);
  }

  return rows;
}

function readSummary(modelKeyword) {
  var sheet = SpreadsheetApp.getActiveSpreadsheet().getSheetByName('ModelSummary');
  if (!sheet) return [];

  var data = sheet.getDataRange().getValues();
  if (data.length <= 1) return [];

  var headers = data[0];
  var modelKeyIndex = headers.indexOf('모델키');
  var searchKeyIndex = headers.indexOf('검색키');
  var modelIndex = headers.indexOf('모델');
  var brandIndex = headers.indexOf('브랜드');
  var searchWord = normalizeText(modelKeyword);
  var rows = [];

  for (var r = 1; r < data.length; r++) {
    var row = data[r];

    if (searchWord) {
      var modelKey = modelKeyIndex >= 0 ? normalizeText(row[modelKeyIndex]) : '';
      var searchKey = searchKeyIndex >= 0 ? normalizeText(row[searchKeyIndex]) : '';
      var model = modelIndex >= 0 ? normalizeText(row[modelIndex]) : '';
      var brand = brandIndex >= 0 ? normalizeText(row[brandIndex]) : '';
      var brandModel = brand + modelKey + searchKey + model;
      if (modelKey.indexOf(searchWord) === -1 && searchKey.indexOf(searchWord) === -1 && model.indexOf(searchWord) === -1 && brandModel.indexOf(searchWord) === -1) {
        continue;
      }
    }

    var obj = {};
    headers.forEach(function(header, i) {
      obj[header] = row[i];
    });
    rows.push(obj);
  }

  return rows;
}

function readMarket(modelKeyword) {
  var sheet = SpreadsheetApp.getActiveSpreadsheet().getSheetByName('Market');
  if (!sheet) return [];

  var data = sheet.getDataRange().getValues();
  if (data.length <= 1) return [];

  var headers = data[0];
  var modelIndex = headers.indexOf('모델');
  var searchWord = normalizeText(modelKeyword);
  var rows = [];

  for (var r = 1; r < data.length; r++) {
    var row = data[r];

    if (searchWord && modelIndex >= 0) {
      var model = normalizeText(row[modelIndex]);
      if (model.indexOf(searchWord) === -1) {
        continue;
      }
    }

    var obj = {};
    headers.forEach(function(header, i) {
      obj[header] = row[i];
    });
    rows.push(obj);
  }

  return rows;
}

function doGet(e) {
  var action = e.parameter.action;
  var callback = e.parameter.callback;
  var model = e.parameter.model || '';

  if (action === 'summary') {
    return jsonResponse(readSummary(model), callback);
  }

  if (action === 'read') {
    return jsonResponse(readMarket(model), callback);
  }

  return jsonResponse({ error: 'Unsupported action' }, callback);
}
