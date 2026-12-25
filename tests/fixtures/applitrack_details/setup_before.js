var addthis_config = {
          services_compact: 'email, facebook, twitter, more',
          services_exclude: 'print'
}

var VacanciesAreOnThisPage = true

//window.onerror = function nada(){}

function applyFor(posJobCode,posFirstChoice,posSpecialty){
	if (document.layers){
		alert("Please go back and then click 'Start an Application' to apply for this position.")
		return false;
	}
	var OpenWin = true
	try {
		if (typeof self.opener.updateApp == "boolean"){ OpenWin = false }
	} catch (e) {
		OpenWin = true
	}
}
/* Deprecated; use AppliTrack_SearchExecute() */
function AppliTrack_$(id) {
    var o = null;
    if( document.layers ) {
        o = document.layers[id];
    } else if( document.getElementById ) {
        o = document.getElementById(id);
    }
    return o;
}
setTimeout('AppliTrackInit()',100)
